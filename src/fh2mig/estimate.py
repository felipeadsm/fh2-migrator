"""Medição de vazão e estimativa de tempo (download, upload, total)."""
from __future__ import annotations

import asyncio
import shutil
import statistics
import time
from dataclasses import dataclass, asdict
from pathlib import Path

import httpx

from .cloud import CloudSource
from .state import FILE_KINDS, State

UPLOAD_KINDS = ("media_file", "wayline", "model")
ASSUMED_BPS = 20 * 1024 * 1024  # 20 MiB/s quando nada foi medido nem configurado


@dataclass
class Rates:
    download_bps: float = ASSUMED_BPS
    download_measured: bool = False
    upload_bps: float = ASSUMED_BPS
    upload_source: str = "assumido"  # medido | configurado | assumido (= download)
    api_s: float = 0.4
    api_measured: bool = False
    sample_files: int = 0
    sample_bytes: int = 0

    def as_dict(self) -> dict:
        return asdict(self)


async def probe(cloud: CloudSource, state: State, *, concurrency: int, upload_mbps: float | None,
                max_files: int = 8, max_bytes: int = 128 * 1024 * 1024, verify_tls: bool = True) -> Rates:
    """Baixa uma amostra (descartada, nada vai a disco) para medir vazão e latência de API."""
    rows = state.query(
        "SELECT project, source_id, size FROM items WHERE kind='media_file' AND dl_status!='excluded' AND size BETWEEN ? AND ? "
        "ORDER BY RANDOM() LIMIT ?", (256 * 1024, 64 * 1024 * 1024, max_files * 3))
    rates = Rates()
    picked, total = [], 0
    for r in rows:
        if len(picked) >= max_files or total + r["size"] > max_bytes:
            continue
        picked.append(r)
        total += r["size"]
    if picked:
        lat = []
        urls = []
        for r in picked:
            t0 = time.monotonic()
            try:
                urls.append(await cloud.media_url(r["project"], r["source_id"]))
                lat.append(time.monotonic() - t0)
            except Exception:
                continue
        if lat:
            rates.api_s = statistics.median(lat)
            rates.api_measured = True
        if urls:
            got = 0
            async with httpx.AsyncClient(timeout=120, verify=verify_tls, follow_redirects=True) as c:
                sem = asyncio.Semaphore(concurrency)

                async def pull(u: str) -> int:
                    n = 0
                    async with sem:
                        try:
                            async with c.stream("GET", u) as resp:
                                if resp.status_code != 200:
                                    return 0
                                async for chunk in resp.aiter_bytes(1 << 20):
                                    n += len(chunk)
                        except httpx.HTTPError:
                            return n
                    return n

                t0 = time.monotonic()
                res = await asyncio.gather(*(pull(u) for u in urls))
                el = max(time.monotonic() - t0, 1e-6)
                got = sum(res)
            if got > 0:
                rates.download_bps = got / el
                rates.download_measured = True
                rates.sample_files = len(urls)
                rates.sample_bytes = got
    if upload_mbps:
        rates.upload_bps = upload_mbps * 1_000_000 / 8
        rates.upload_source = "configurado"
    else:
        rates.upload_bps = rates.download_bps
        rates.upload_source = "assumido (= download)"
    return rates


def _remaining(state: State, phase: str, kinds: tuple[str, ...], project: str | None) -> tuple[int, int, int]:
    col = "dl_status" if phase == "download" else "up_status"
    q = (f"SELECT COUNT(*) n, COALESCE(SUM(size),0) b, "
         f"COALESCE(SUM(CASE WHEN kind='wayline' THEN 1 ELSE 0 END),0) w FROM items "
         f"WHERE {col} NOT IN ('done','excluded') AND kind IN ({','.join('?' * len(kinds))})")
    args: list = list(kinds)
    if project:
        q += " AND project=?"
        args.append(project)
    r = state.query(q, tuple(args))[0]
    return int(r["n"]), int(r["b"]), int(r["w"])


def estimate(state: State, rates: Rates, concurrency: int, *, project: str | None = None,
             disk_dir: Path | None = None) -> dict:
    dl_n, dl_b, dl_w = _remaining(state, "download", FILE_KINDS, project)
    up_n, up_b, up_w = _remaining(state, "upload", UPLOAD_KINDS, project)
    # cada arquivo custa chamadas de API (URL assinada; rotas: detalhe) além dos bytes
    dl_s = dl_b / rates.download_bps + (dl_n * rates.api_s * 1.5 + dl_w * rates.api_s) / concurrency
    up_s = up_b / rates.upload_bps + (up_n * rates.api_s * 3 + up_w * 2.0) / concurrency
    out = {
        "download": {"files": dl_n, "bytes": dl_b, "seconds": dl_s},
        "upload": {"files": up_n, "bytes": up_b, "seconds": up_s},
        "two_phase_seconds": dl_s + up_s,
        "stream_seconds": min(dl_s + up_s, max(dl_s, up_s) * 1.10),  # paralelo nunca pior que sequencial
        "rates": rates.as_dict(),
    }
    if disk_dir is not None:
        d = disk_dir
        while not d.exists() and d != d.parent:
            d = d.parent
        free = shutil.disk_usage(d).free
        out["disk"] = {"free_bytes": free, "needed_two_phase_bytes": dl_b,
                       "enough_two_phase": free > dl_b * 1.02}
    return out
