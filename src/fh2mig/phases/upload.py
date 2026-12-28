"""Fase 3 — envio ao FlightHub 2 On-Premises.

Padrão: STS do projeto -> PUT no storage -> callback de registro. Valide num projeto
de teste do OP antes de rodar em produção: o contrato foi medido na V2.0.0 e na V2.1.0 e pode mudar.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path

import httpx

from .. import convert3d
from ..config import Settings
from ..errors import ApiError, FH2Error, UploadError
from ..meter import Meter
from ..onprem import OnPrem
from ..names import norm, sibling_names
from ..paths import resolve_path, sniff_ext
from ..redact import scrub
from ..state import State
from ..storage import StsCache, object_key, upload_file

DEFAULT_UP_KINDS = ("media_folder", "media_file", "wayline")
EXPERIMENTAL_UP_KINDS = ("model", "map_groups", "flight_areas")
WAYLINE_POLL_S = 2.0
RESERVED_LAYERS = {"default", "share", "visualcone"}
MODEL_FILE_TYPE = {"model_2d": 8, "model_3d": 9}


class Uploader:
    def __init__(self, op: OnPrem, state: State, settings: Settings, root: Path, *, convert_models: bool = False,
                 convert_max_mib: int = convert3d.DEFAULT_MAX_MIB):
        self.op, self.state, self.s, self.root = op, state, settings, root
        self.convert_models, self.convert_max_mib = convert_models, convert_max_mib
        self.sts = StsCache(op.sts)
        self._dest: dict[str, str] = {}
        self._lock = asyncio.Lock()
        self._mlock = asyncio.Lock()
        self._wlock = asyncio.Lock()
        self._sibs: dict[str, dict[str, str]] = {}

    # --- projeto -------------------------------------------------------------
    async def ensure_project(self, src_uuid: str) -> str:
        async with self._lock:
            if src_uuid in self._dest:
                return self._dest[src_uuid]
            row = next((p for p in self.state.projects() if p["source_uuid"] == src_uuid), None)
            if row is None:
                raise UploadError(f"projeto {src_uuid} desconhecido — rode 'analyze' antes")
            if row["dest_uuid"]:
                self._dest[src_uuid] = row["dest_uuid"]
                return row["dest_uuid"]
            org = self.s.org_uuid
            if not org:
                raise UploadError("organização do OP desconhecida: defina ONPREM_ORG_UUID")
            wanted = self.s.dest_name_for(row["name"])
            op_projects = await self.op.list_projects(org)
            for p in op_projects:
                if norm(str(p.get("name", ""))) == norm(wanted) or str(p.get("uuid") or p.get("project_uuid")) == wanted:
                    dest = str(p.get("uuid") or p.get("project_uuid"))
                    break
            else:
                if not self.s.create_missing_projects:
                    have = ", ".join(repr(p.get("name")) for p in op_projects) or "nenhum"
                    raise UploadError(f"projeto {wanted!r} (origem {row['name']!r}) não existe no OP e CREATE_MISSING_PROJECTS=false; "
                                      f"projetos no OP: {have}. Ajuste PROJECT_MAP.")
                meta = json.loads(row["meta"] or "{}")
                payload = {"name": row["name"], "introduction": meta.get("introduction") or ""}
                for k in ("project_work_center_point", "project_crs_config", "project_share_config"):
                    if meta.get(k) is not None:
                        payload[k] = meta[k]
                created = await self.op.create_project(org, payload)
                dest = str(created.get("uuid") or created.get("project_uuid") or "")
                if not dest:
                    raise UploadError("Create Project respondeu sem uuid")
            self.state.set_project(src_uuid, row["name"], dest_uuid=dest)
            self._dest[src_uuid] = dest
            return dest

    # --- itens ---------------------------------------------------------------
    def _parent_dest(self, item) -> int:
        if not item["parent_id"]:
            return 0
        p = self.state.find(item["project"], "media_folder", item["parent_id"])
        return int(p["dest_id"]) if p and p["dest_id"] else 0

    async def _put(self, ws: str, local: Path, *parts: str) -> str:
        sts = await self.sts.get(ws)
        key = object_key(sts, *parts)
        await asyncio.to_thread(upload_file, sts, local, key)
        return key

    def _folder_name(self, folder) -> str:
        names = self._sibs.get(folder["project"])
        if names is None:
            names = self._sibs[folder["project"]] = sibling_names(self.state, folder["project"])
        return names.get(folder["source_id"]) or folder["name"] or folder["source_id"]

    async def up_media_folder(self, item, ws: str) -> str:
        if item["parent_id"] and not self._parent_dest(item):
            raise UploadError("pasta-pai ainda não criada no destino")
        return str(await self.op.media_folder(ws, self._folder_name(item), self._parent_dest(item)))

    def _folder_path(self, item) -> str:
        """Caminho da pasta do arquivo com os NOMES ORIGINAIS da Cloud (não o rel_path local, que troca ':' por '_').
        O callback de upload do OP ignora parent_id e posiciona o arquivo por `path`, reaproveitando pastas pelo nome."""
        names: list[str] = []
        pid, seen = item["parent_id"], set()
        while pid and pid not in seen:
            seen.add(pid)
            p = self.state.find(item["project"], "media_folder", pid)
            if p is None:
                break
            names.append(self._folder_name(p))
            pid = p["parent_id"]
        return "/".join(reversed(names))

    async def up_media_file(self, item, ws: str) -> str:
        local = resolve_path(self.root, item["local_path"])
        if not local.is_file():
            raise UploadError("arquivo local ausente — rode 'download' de novo")
        meta = json.loads(item["meta"] or "{}")
        fname = local.name
        key = await self._put(ws, local, "migration", item["source_id"], fname)
        body = {"object_key": key, "name": fname, "automatic_rename": True,
                "metadata": {"migrated_from": "fh2-cloud", "source_file_id": item["source_id"],
                             **{k: v for k, v in meta.items() if k in ("create_at", "shoot_position", "wayline_info",
                                                                       "wayline_action_uuid", "drone_model_key",
                                                                       "payload_model_key")}}}
        if meta.get("sub_file_type") is not None:
            body["sub_file_type"] = meta["sub_file_type"]
        if meta.get("file_type") is not None:  # sem isso o OP classifica vídeo como imagem e o esconde da listagem
            body["file_type"] = meta["file_type"]
        folder = self._folder_path(item)
        if folder:
            body["path"] = folder
        return str((await self.op.media_callback(ws, body)).get("id") or "")

    async def _wayline_parent(self, ws: str, project: str, src_folder: str | None) -> str:
        """Recria no OP a cadeia de pastas da rota (pais primeiro). O que já foi criado fica no estado."""
        tree = (self.state.kv_get(f"wltree:{project}") or {}).get("folders") or {}
        if not src_folder or src_folder not in tree:
            return ""
        async with self._wlock:
            default = self.state.kv_get(f"wl_default:{ws}")
            if default is None:
                default = await self.op.wayline_default_folder(ws)
                self.state.kv_set(f"wl_default:{ws}", default)

            async def dest_of(fid: str, seen: frozenset = frozenset()) -> str:
                f = tree.get(fid)
                if f is None or f.get("default") or fid in seen:
                    return default
                key = f"wl_folder:{ws}:{fid}"
                known = self.state.kv_get(key)
                if known:
                    return str(known)
                made = await self.op.wayline_folder(ws, f["name"], await dest_of(f.get("parent_id") or "", seen | {fid}))
                if not made:
                    raise UploadError(f"OP não devolveu id ao criar a pasta de rotas {f['name']!r}")
                self.state.kv_set(key, made)
                return made

            return await dest_of(src_folder)

    async def _wayline_import(self, ws: str, key: str, name: str, parent: str) -> tuple[str, int]:
        """Um import e a espera do parse (assíncrono no OP). Devolve (uuid, code); code 0 = ok."""
        rid = str(uuid.uuid4())
        body = {"object_key": key, "name": name, "file_type": 5, "file_source": 2, "request_id": rid,
                "timestamp": int(time.time() * 1000)}
        if parent:
            body["parent_id"] = parent
        res = await self.op.wayline_import(ws, body)
        rid = res.get("request_id") or rid
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            st = await self.op.wayline_state(ws, rid)
            if st.get("state") == 2 and not st.get("code"):
                return str(res.get("uuid") or ""), 0
            if st.get("state") == 3 or (st.get("state") == 2 and st.get("code")):
                return "", int(st.get("code") or -1)
            await asyncio.sleep(WAYLINE_POLL_S)
        raise UploadError("import da rota não concluiu em 180s")

    async def up_wayline(self, item, ws: str) -> str:
        """O OP exige nome único na biblioteca de rotas inteira (mesmo em outra pasta) e recusa '_' no nome:
        ambos voltam como code 214003 (medido). Troca '_' por '-' e, se o nome já existir, acrescenta ' (2)', ' (3)'."""
        local = resolve_path(self.root, item["local_path"])
        if not local.is_file():
            raise UploadError("KMZ local ausente — rode 'download' de novo")
        key = await self._put(ws, local, "migration", item["source_id"], "wayline.kmz")
        parent = await self._wayline_parent(ws, item["project"], item["parent_id"])
        base = (item["name"] or local.stem).replace("_", "-")
        code = 0
        for n in range(1, 6):
            name = base if n == 1 else f"{base} ({n})"
            dest, code = await self._wayline_import(ws, key, name, parent)
            if code == 0:
                if name != (item["name"] or local.stem):
                    self.state.kv_set(f"wl_renamed:{ws}:{item['source_id']}", {"de": item["name"], "para": name})
                return dest
            if code != 214003:
                break
        raise UploadError(f"import da rota falhou no OP (code={code}); nome {base!r} recusado ou repetido")

    async def _model_parent(self, ws: str, folder: str) -> int:
        """Recria no OP a pasta do modelo (a biblioteca da Cloud é hierárquica). Reaproveita pasta que já existe com o
        mesmo nome (o OP traz pastas próprias, como '2DConstructRecord', e recusa duplicada: code 217001)."""
        parent, acc = 0, ""
        async with self._mlock:
            for part in [x for x in folder.split("/") if x]:
                acc = f"{acc}/{part}" if acc else part
                key = f"model_folder:{ws}:{acc}"
                known = self.state.kv_get(key)
                if known is None:
                    items, _, _ = await self.op.model_children(ws, parent)
                    hit = next((r for r in items if r.get("file_type") == 1 and r.get("name") == part), None)
                    known = int(hit["id"]) if hit else await self.op.model_folder(ws, part, parent)
                    self.state.kv_set(key, known)
                parent = int(known)
        return parent

    async def up_model(self, item, ws: str) -> str:
        local = resolve_path(self.root, item["local_path"])
        if not local.is_file():
            raise UploadError("modelo local ausente — rode 'download' de novo")
        meta = json.loads(item["meta"] or "{}")
        if self.convert_models:  # o OP só processa 3D Tiles: obj/ply/normal_ply viram b3dm/pnts antes do envio
            try:
                local, info = await asyncio.to_thread(convert3d.prepare, local, self.root / "_convertidos",
                                                      max_mib=self.convert_max_mib)
            except convert3d.ConvertError as exc:
                raise UploadError(f"modelo não convertível: {exc}") from exc
            if info:
                self.state.kv_set(f"model_conv:{item['key']}", info)
        ext = sniff_ext(local)
        fname = local.stem + ext if ext and local.suffix.lower() != ext else local.name  # TIFF salvo como .zip em downloads antigos
        key = await self._put(ws, local, "migration", item["source_id"], fname)
        body = {"object_key": key, "name": item["name"] or local.name, "show_on_map": bool(meta.get("show_on_map"))}
        if meta.get("folder"):
            body["parent_id"] = await self._model_parent(ws, meta["folder"])
        if meta.get("file_type") in MODEL_FILE_TYPE:
            body["file_type"] = MODEL_FILE_TYPE[meta["file_type"]]
        return str((await self.op.model_callback(ws, body)).get("id") or "")

    async def up_map_groups(self, item, ws: str) -> str:
        """Camadas e elementos. Idempotente: cada camada e elemento criado no OP é registrado no estado
        logo após o POST, então repetir (ou retomar após falha) não recria nada."""
        proj = item["project"]
        gkey = lambda gid: f"map:{proj}:g:{gid}"  # noqa: E731
        ekey = lambda eid: f"map:{proj}:e:{eid}"  # noqa: E731
        groups = json.loads(item["meta"] or "{}").get("groups") or []
        op_groups = await self.op.map_groups(ws)
        existing = {str(g.get("name", "")).casefold(): str(g["id"]) for g in op_groups}
        system = {g.get("type"): str(g["id"]) for g in op_groups if g.get("type") and not g.get("pid")}  # camadas de sistema do OP
        known = {x["id"] for x in groups}
        gid_map: dict[str, str] = {}
        for g in groups:  # camadas já criadas em execuções anteriores
            done = self.state.kv_get(gkey(g["id"]))
            if done:
                gid_map[g["id"]] = done
        pending = [g for g in groups if g["id"] not in gid_map]
        for _ in range(8):  # pais antes dos filhos
            nxt = []
            for g in pending:
                pid = g.get("pid")
                if pid and pid in known and pid not in gid_map:
                    nxt.append(g)
                    continue
                name = str(g.get("name") or "")
                stype = g.get("type") or 0
                if stype and stype in system:  # camada de sistema (padrão, compartilhada, app DJI): o OP já tem a sua
                    gid_map[g["id"]] = system[stype]
                elif name.casefold() in RESERVED_LAYERS and name.casefold() in existing:
                    gid_map[g["id"]] = existing[name.casefold()]
                elif stype and not g.get("elements"):  # sistema vazia sem equivalente no OP (ex.: nuvem de terceiros)
                    gid_map[g["id"]] = ""
                else:
                    gid_map[g["id"]] = await self.op.map_group(ws, name, gid_map.get(pid))
                self.state.kv_set(gkey(g["id"]), gid_map[g["id"]])
            if not nxt:
                break
            pending = nxt
        sent = before = 0
        type_map = dict(self.s.element_type_map)
        skipped: dict[int, int] = {}
        for g in groups:
            for el in g.get("elements") or []:
                res = dict(el.get("resource") or {})
                if res.get("type") not in type_map:  # sem equivalente documentado: não inventa, só conta
                    skipped[res.get("type")] = skipped.get(res.get("type"), 0) + 1
                    continue
                if self.state.kv_get(ekey(el["id"])):
                    sent += 1
                    before += 1
                    continue
                res["type"] = type_map[res["type"]]
                dest = await self.op.map_element(ws, gid_map[g["id"]], {"name": el.get("name"), "desc": el.get("desc") or "",
                                                                         "resource": res})
                self.state.kv_set(ekey(el["id"]), dest or "ok")
                sent += 1
        note = "; ignorados por tipo sem equivalente (configure ELEMENT_TYPE_MAP): " +             ", ".join(f"tipo {t} x{n}" for t, n in sorted(skipped.items(), key=lambda x: str(x[0]))) if skipped else ""
        again = f" ({before} já enviados antes)" if before else ""
        return f"{sent} elementos{again}{note}"

    async def up_flight_areas(self, item, ws: str) -> str:
        n = 0
        for a in json.loads(item["meta"] or "{}").get("areas") or []:
            content = a.get("content") or a.get("geometry")
            if not (a.get("name") and a.get("type") and content):
                raise UploadError("formato de área de voo não reconhecido — migre manualmente pelo arquivo geofence")
            await self.op.flight_area(ws, {"name": str(a["name"])[:28], "type": a["type"], "content": content})
            n += 1
        return f"{n} áreas"

    async def upload_item(self, item) -> None:
        ws = await self.ensure_project(item["project"])
        fn = {"media_folder": self.up_media_folder, "media_file": self.up_media_file, "wayline": self.up_wayline,
              "model": self.up_model, "map_groups": self.up_map_groups, "flight_areas": self.up_flight_areas}[item["kind"]]
        dest = await fn(item, ws)
        self.state.mark(item["key"], up_status="done", up_error=None, dest_id=dest)

    async def create_folders(self, rows) -> tuple[int, int]:
        """Cria só as pastas dadas (pai antes de filho), sem enviar arquivos. Devolve (criadas, falhas)."""
        ok = bad = 0
        for it in sorted(rows, key=lambda r: (r["rel_path"] or "").count("/")):
            try:
                await self.upload_item(it)
                ok += 1
            except (FH2Error, httpx.HTTPError, OSError, KeyError, ValueError) as exc:
                bad += 1
                self.state.mark(it["key"], up_status="failed", up_error=scrub(f"{type(exc).__name__}: {exc}", self.s.secrets))
        return ok, bad

    # --- execução ---------------------------------------------------------------
    async def run(self, kinds: tuple[str, ...], *, project: str | None = None, concurrency: int = 4,
                  meter: Meter | None = None, require_downloaded: bool = True) -> Meter:
        q = (f"SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM items WHERE up_status='pending' "
             f"AND kind IN ({','.join('?' * len(kinds))})" + (" AND dl_status='done'" if require_downloaded else "")
             + (" AND project=?" if project else ""))
        tot = self.state.query(q, (*kinds, *([project] if project else [])))[0]
        meter = meter or Meter(int(tot["n"]), int(tot["b"]))

        async def guarded(item) -> None:
            try:
                await self.upload_item(item)
                meter.file_done(True)
                meter.add_bytes(int(item["size"] or 0))
            except (FH2Error, httpx.HTTPError, OSError, KeyError, ValueError) as exc:
                meter.file_done(False)
                self.state.mark(item["key"], up_status="failed", up_error=scrub(f"{type(exc).__name__}: {exc}", self.s.secrets))

        # pastas em ordem de profundidade (pai antes de filho), sequencial
        if "media_folder" in kinds:
            folders = [r for r in self.state.pending("upload", ("media_folder",), project, 10**9)]
            for it in sorted(folders, key=lambda r: (r["rel_path"] or "").count("/")):
                await guarded(it)
        rest = tuple(k for k in kinds if k != "media_folder")
        sem = asyncio.Semaphore(concurrency)

        async def bounded(it) -> None:
            async with sem:
                await guarded(it)

        after = 0
        while rest:
            rows = self.state.pending("upload", rest, project, 500, after)
            if not rows:
                break
            after = rows[-1]["rid"]
            todo = [r for r in rows if r["dl_status"] == "done" or not require_downloaded]
            await asyncio.gather(*(bounded(r) for r in todo))
        return meter
