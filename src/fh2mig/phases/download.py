"""Fase 2 — download para disco (retomável, com sha256) e exportação dos JSONs."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Awaitable, Callable

import httpx

from ..cloud import CloudSource
from ..errors import ApiError, DownloadError, FH2Error
from ..meter import Meter
from ..paths import safe_join, safe_name, sniff_ext, store_path
from ..redact import scrub
from ..state import FILE_KINDS, State

URL_MAX_AGE_S = 1200  # URLs assinadas são renovadas depois de 20 min
KIND_DIR = {"media_file": "media", "media_folder": "media", "wayline": "waylines", "model": "models",
            "offline_map": "offline_map", "flight_areas_file": "flight_areas", "track": "tracks"}
OnDone = Callable[[dict, Path | None], Awaitable[None]]


def project_dirs(state: State) -> dict[str, str]:
    out: dict[str, str] = {}
    used: set[str] = set()
    for p in state.projects():
        name = safe_name(p["name"] or p["source_uuid"])
        if name in used:
            name = f"{name}~{p['source_uuid'][:8]}"
        used.add(name)
        out[p["source_uuid"]] = name
    return out


def local_path(root: Path, pdirs: dict[str, str], item) -> Path:
    pdir = pdirs.get(item["project"], safe_name(item["project"]))
    rel = item["rel_path"] or f"{item['source_id']}.bin"
    return safe_join(root, pdir, KIND_DIR.get(item["kind"], item["kind"]), *rel.split("/"))


async def stream_download(client: httpx.AsyncClient, url: str, dest: Path, expected_size: int = 0,
                          meter: Meter | None = None, chunk: int = 1 << 20) -> tuple[int, str]:
    """Baixa com retomada via Range para <dest>.part; devolve (bytes, sha256)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    offset = part.stat().st_size if part.exists() else 0
    if offset and expected_size and offset > expected_size:
        part.unlink()
        offset = 0
    h = hashlib.sha256()
    if offset:
        with part.open("rb") as f:
            for b in iter(lambda: f.read(1 << 20), b""):
                h.update(b)
    headers = {"Range": f"bytes={offset}-"} if offset else {}
    async with client.stream("GET", url, headers=headers) as r:
        if r.status_code == 416 and expected_size and offset == expected_size:
            pass  # já estava completo
        elif r.status_code not in (200, 206):
            raise DownloadError(f"HTTP {r.status_code} ao baixar", status=r.status_code)
        else:
            if r.status_code == 200 and offset:  # servidor ignorou Range: recomeça
                offset, h = 0, hashlib.sha256()
                part.unlink(missing_ok=True)
            clen = int(r.headers.get("content-length") or 0)
            with part.open("ab" if offset else "wb") as f:
                async for data in r.aiter_bytes(chunk):
                    f.write(data)
                    h.update(data)
                    if meter:
                        meter.add_bytes(len(data))
            got = part.stat().st_size
            if clen and got != offset + clen:
                raise DownloadError(f"download truncado ({got} != {offset + clen})")
    size = part.stat().st_size
    if expected_size and size != expected_size:
        # tolera divergência da listagem quando o servidor entregou tudo que anunciou
        if not (r.status_code in (200, 206) and int(r.headers.get("content-length") or -1) + offset == size):
            part.unlink(missing_ok=True)
            raise DownloadError(f"tamanho {size} != esperado {expected_size}")
    os.replace(part, dest)
    return size, h.hexdigest()


class Downloader:
    def __init__(self, cloud: CloudSource, state: State, root: Path, *, concurrency: int, verify_tls: bool = True,
                 secrets: tuple[str, ...] = (), transport: httpx.AsyncBaseTransport | None = None,
                 backoff: float = 1.0):
        self.backoff = backoff
        self.cloud, self.state, self.root = cloud, state, root
        self.conc = concurrency
        self.secrets = secrets
        self.pdirs = project_dirs(state)
        # cliente do CDN: NUNCA envia headers de autenticação FH2
        self.cdn = httpx.AsyncClient(timeout=httpx.Timeout(60, read=120), verify=verify_tls, follow_redirects=True,
                                     transport=transport)
        self._refresh_lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self.cdn.aclose()

    async def _fresh_url(self, item, force: bool = False) -> str | None:
        kind, proj, sid = item["kind"], item["project"], item["source_id"]
        fresh = item["url"] and item["url_at"] and (time.time() - item["url_at"]) < URL_MAX_AGE_S
        if fresh and not force:
            return item["url"]
        if kind == "media_file":
            url = await self.cloud.media_url(proj, sid)
        elif kind == "wayline":
            url = (await self.cloud.wayline_detail(proj, sid)).get("download_url")
        elif kind == "model":
            url = await self.cloud.model_download_url(proj, sid)
        elif kind == "offline_map":
            url = (await self.cloud.offline_map_file(proj)).get("url")
        elif kind == "flight_areas_file":
            url = (await self.cloud.flight_areas_file(proj)).get("url")
        else:
            return item["url"]
        return url  # URL assinada fica só em memória: nunca vai para o estado em disco

    async def fetch(self, item, meter: Meter | None = None) -> Path | None:
        """Baixa um item; devolve o caminho local (None = nada a gravar)."""
        key, kind = item["key"], item["kind"]
        if kind == "media_folder":
            local_path(self.root, self.pdirs, item).mkdir(parents=True, exist_ok=True)
            self.state.mark(key, dl_status="done")
            return None
        dest = local_path(self.root, self.pdirs, item)
        if kind == "track":
            tr = await self.cloud.track(item["project"], item["source_id"])
            if tr is None:
                self.state.mark(key, dl_status="done", dl_error="sem trilha na DJI")
                return None
            dest.parent.mkdir(parents=True, exist_ok=True)
            data = json.dumps(tr, ensure_ascii=False).encode()
            dest.write_bytes(data)
            self.state.mark(key, dl_status="done", local_path=store_path(self.root, dest), sha256=hashlib.sha256(data).hexdigest())
            if meter:
                meter.add_bytes(len(data))
            return dest
        last: Exception | None = None
        for attempt in range(3):
            try:
                url = await self._fresh_url(item, force=attempt > 0)
                if not url:
                    raise DownloadError("sem URL de download")
                size, sha = await stream_download(self.cdn, url, dest, int(item["size"] or 0), meter)
                if kind == "model":  # 2D é TIFF: o nome local '.zip' enganaria o OP
                    ext = sniff_ext(dest)
                    if ext and dest.suffix.lower() != ext:
                        dest = dest.replace(dest.with_suffix(ext))
                # a URL assinada já cumpriu o papel: não deixa credencial temporária no estado
                self.state.mark(key, dl_status="done", dl_error=None, local_path=store_path(self.root, dest), sha256=sha, url=None)
                return dest
            except (DownloadError, ApiError, httpx.HTTPError, OSError, ValueError) as exc:
                last = exc
                await asyncio.sleep(min(20.0, self.backoff * 2 ** attempt))
        msg = scrub(f"{type(last).__name__}: {last}", self.secrets)
        self.state.mark(key, dl_status="failed", dl_error=msg)
        raise DownloadError(msg)

    async def run(self, kinds: tuple[str, ...], *, project: str | None = None, meter: Meter | None = None,
                  on_done: OnDone | None = None, limit: int | None = None) -> Meter:
        q = ("SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM items WHERE dl_status='pending' "
             f"AND kind IN ({','.join('?' * len(kinds))})" + (" AND project=?" if project else ""))
        tot = self.state.query(q, (*kinds, *([project] if project else [])))[0]
        meter = meter or Meter(int(tot["n"]), int(tot["b"]))
        queue: asyncio.Queue = asyncio.Queue(maxsize=self.conc * 4)
        stop = asyncio.Event()

        async def producer() -> None:
            after, sent = 0, 0
            while not stop.is_set():
                rows = self.state.pending("download", kinds, project, 500, after)
                if not rows:
                    break
                for r in rows:
                    await queue.put(r)
                    sent += 1
                    if limit and sent >= limit:
                        return
                after = rows[-1]["rid"]

        async def worker() -> None:
            while True:
                item = await queue.get()
                if item is None:
                    return
                try:
                    path = await self.fetch(item, meter)
                    meter.file_done(True)
                    if on_done:
                        await on_done(dict(item), path)
                except (FH2Error, httpx.HTTPError, OSError) as exc:
                    meter.file_done(False)
                    self.state.mark(item["key"], dl_error=scrub(exc, self.secrets))

        workers = [asyncio.create_task(worker()) for _ in range(self.conc)]
        try:
            await producer()
        finally:
            for _ in workers:
                await queue.put(None)
            await asyncio.gather(*workers)
        return meter


def export_json(state: State, root: Path) -> int:
    """Grava os conteúdos JSON do inventário (projeto, dispositivos, anotações, áreas, histórico...)."""
    pdirs = project_dirs(state)
    n = 0
    files = {"project_meta": "project.json", "devices": "devices.json", "auto_record": "auto_record.json",
             "map_groups": "map_annotations.json", "flight_areas": "flight_areas.json",
             "offline_map_info": "offline_map_info.json"}
    for row in state.query("SELECT * FROM items WHERE kind IN (%s)" % ",".join("?" * len(files)), tuple(files)):
        dest = safe_join(root, pdirs.get(row["project"], row["project"]), "meta", files[row["kind"]])
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(json.loads(row["meta"] or "{}"), indent=2, ensure_ascii=False), encoding="utf-8")
        state.mark(row["key"], dl_status="done", local_path=store_path(root, dest))
        n += 1
    by_project: dict[str, list] = {}
    for row in state.query("SELECT key, project, meta FROM items WHERE kind='task' ORDER BY project, source_id"):
        by_project.setdefault(row["project"], []).append(row)
    for proj, rows in by_project.items():
        dest = safe_join(root, pdirs.get(proj, proj), "meta", "tasks.jsonl")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("w", encoding="utf-8") as f:
            for r in rows:
                f.write((r["meta"] or "{}").strip() + "\n")
        for r in rows:
            state.mark(r["key"], dl_status="done", local_path=store_path(root, dest))
        n += 1
    return n
