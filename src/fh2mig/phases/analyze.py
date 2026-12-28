"""Fase 1 — análise geral: inventaria tudo que a API da Cloud expõe e grava no estado (somente leitura)."""
from __future__ import annotations

import asyncio
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

from ..cloud import CloudSource
from ..errors import ApiError, FH2Error
from ..paths import build_folder_paths, file_name, safe_name
from ..state import State

ALL_GROUPS = ("meta", "media", "trash", "waylines", "models", "map", "areas", "offline", "tasks")
_MEDIA_KEEP = ("uuid", "sub_file_type", "file_type", "create_at", "update_at", "shoot_position", "photo_position",
               "gimbal_pitch", "gimbal_roll", "gimbal_yaw", "flight_yaw", "focal_length", "zoom_factor",
               "wayline_action_uuid", "wayline_info", "payload_model_key", "drone_model_key", "suffix", "media_task_type")
Log = Callable[[str], None]


def _media_item(project: str, r: dict) -> dict | None:
    rid = r.get("id")
    if rid is None:
        return None
    pid = (r.get("p_infos") or {}).get("pid") or None
    base = {"project": project, "source_id": str(rid), "parent_id": pid, "name": r.get("name") or str(rid)}
    if r.get("file_type") == 1:
        return {**base, "kind": "media_folder", "meta": {"uuid": r.get("uuid"), "sub_file_type": r.get("sub_file_type"),
                                                         "create_at": r.get("create_at")}}
    return {**base, "kind": "media_file", "size": int(r.get("size") or 0),  # original_url NÃO é guardada: é credencial temporária
            
            "meta": {k: r.get(k) for k in _MEDIA_KEEP if r.get(k) not in (None, "", {})}}


async def _analyze_media(cloud: CloudSource, state: State, project: str, conc: int, log: Log) -> None:
    """Varre a biblioteca pasta a pasta (parent_id). A listagem plana do servidor repete/pula itens (ordem instável),
    por isso cada pasta é validada contra o total que ela mesma declara."""
    _, total = await cloud.media_page(project, 1)
    if not total:
        log("  mídia: biblioteca vazia")
        return
    log(f"  mídia: {total:,} itens declarados pelo servidor; varrendo pasta a pasta")
    t0 = time.monotonic()
    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait("0")
    found = folders = 0
    incomplete: list[dict] = []
    seen_ids: set[str] = set()

    async def worker() -> None:
        nonlocal found, folders
        while True:
            pid = await queue.get()
            try:
                rows, ftotal, ok = await cloud.media_children(project, pid)
                if not ok:
                    incomplete.append({"folder": pid, "got": len(rows), "declared": ftotal})
                items = []
                for r in rows:
                    it = _media_item(project, r)
                    if it is None or it["source_id"] in seen_ids:
                        continue
                    seen_ids.add(it["source_id"])
                    it["parent_id"] = None if pid == "0" else pid  # a pasta consultada é a fonte confiável do pai
                    items.append(it)
                    if it["kind"] == "media_folder":
                        queue.put_nowait(it["source_id"])
                        folders += 1
                state.upsert_items(items)
                found += len(items)
                if folders and (found // 2000) != ((found - len(items)) // 2000):
                    log(f"    {found:,} itens, {folders:,} pastas  ({time.monotonic() - t0:.0f}s)")
            except Exception as exc:  # uma pasta com falha não pode sumir em silêncio
                incomplete.append({"folder": pid, "error": type(exc).__name__})
            finally:
                queue.task_done()

    workers = [asyncio.create_task(worker()) for _ in range(max(1, conc))]
    await queue.join()
    for w in workers:
        w.cancel()
    await asyncio.gather(*workers, return_exceptions=True)
    if found < total:  # o servidor não devolve algumas pastas por inteiro: completa pela listagem plana (une resultados)
        log(f"  mídia: faltam {total - found:,} itens; reconciliando pela listagem plana")

        def take(rows: list[dict]) -> None:
            nonlocal found
            new = []
            for r in rows:
                it = _media_item(project, r)
                if it and it["source_id"] not in seen_ids:
                    seen_ids.add(it["source_id"])
                    new.append(it)
            state.upsert_items(new)
            found += len(new)

        sem = asyncio.Semaphore(max(1, conc))

        async def page(pg: int, size: int) -> None:
            async with sem:
                rows, _ = await cloud.media_page(project, pg, size)
            take(rows)

        for size in (100, 37, 71, 53):  # tamanhos diferentes caem em fronteiras diferentes: a união fecha o total
            rows, _ = await cloud.media_page(project, 1, size)
            take(rows)
            pages = math.ceil(total / max(1, len(rows)))
            await asyncio.gather(*(page(pg, size) for pg in range(2, pages + 1)))
            if found >= total:
                break
        incomplete = [x for x in incomplete if found < total]  # fechou o total: nada mais a apontar
    state.kv_set(f"media_listing_s:{project}", time.monotonic() - t0)
    state.kv_set(f"media_total:{project}", total)
    state.kv_set(f"media_found:{project}", found)
    state.kv_set(f"media_incomplete:{project}", incomplete)
    log(f"  mídia: {found:,} itens encontrados (servidor declara {total:,}); pastas incompletas: {len(incomplete)}")
    _assign_media_paths(state, project)


def _assign_media_paths(state: State, project: str) -> None:
    folders = {r["source_id"]: (r["name"], r["parent_id"]) for r in
               state.query("SELECT source_id,name,parent_id FROM items WHERE project=? AND kind='media_folder'", (project,))}
    fpaths = build_folder_paths(folders)
    files = state.query("SELECT source_id,parent_id,name,meta FROM items WHERE project=? AND kind='media_file'", (project,))
    import json

    seen: dict[str, int] = {}
    ups: list[tuple[str, str]] = []
    folder_ups = [(fpaths[k], f"media_folder:{project}:{k}") for k in fpaths]
    for r in files:
        suffix = (json.loads(r["meta"] or "{}")).get("suffix") or ""
        base = file_name(r["name"], suffix, f"arquivo-{r['source_id']}")
        folder = fpaths.get(r["parent_id"] or "", "")
        rel = f"{folder}/{base}" if folder else base
        if rel in seen:
            stem, dot, ext = base.rpartition(".")
            alt = f"{stem}~{r['source_id']}.{ext}" if dot else f"{base}~{r['source_id']}"
            rel = f"{folder}/{alt}" if folder else alt
        seen[rel] = 1
        ups.append((rel, f"media_file:{project}:{r['source_id']}"))
    with state._lock:
        state._db.execute("BEGIN")
        state._db.executemany("UPDATE items SET rel_path=? WHERE key=?", folder_ups + ups)
        state._db.execute("COMMIT")


def _parse_ts(v) -> datetime | None:
    if not v or str(v).startswith("0001"):
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None


async def _analyze_trash(cloud: CloudSource, state: State, project: str, conc: int, log: Log) -> None:
    """Lixeira de mídia: soft delete com retenção (padrão 30 dias). Depois do prazo o servidor elimina de vez,
    então inventariamos o que está lá e quando cada entrada da raiz deixa de existir. Somente leitura."""
    try:
        expire = int((await cloud.trash_config(project)).get("expire_days") or 30)
    except ApiError:
        expire = 30
    roots, total, ok = await cloud.trash_children(project, 0)
    if not roots:
        state.kv_set(f"trash:{project}", {"expire_days": expire, "arquivos": 0, "bytes": 0, "raiz": []})
        log("  lixeira: vazia")
        return
    agg: dict[str, dict] = {}
    queue: asyncio.Queue = asyncio.Queue()
    items: list[dict] = []
    incomplete: list[str] = []
    for r in roots:
        rid = str(r["id"])
        isf = r.get("file_type") == 1
        nm = r.get("name") or rid
        agg[rid] = {"nome": nm, "tipo": "pasta" if isf else "arquivo", "apagado_em": r.get("deleted_at"),
                    "arquivos": 0 if isf else 1, "bytes": 0 if isf else int(r.get("size") or 0), "completa": True}
        items.append({"project": project, "kind": "trash_folder" if isf else "trash_file", "source_id": rid, "name": nm,
                      "rel_path": safe_name(nm, limit=120), "size": 0 if isf else int(r.get("size") or 0),
                      "meta": {"deleted_at": r.get("deleted_at"), "suffix": r.get("suffix")}})
        if isf:
            queue.put_nowait((rid, rid, safe_name(nm, limit=120)))

    async def worker() -> None:
        while True:
            fid, root, prefix = await queue.get()
            try:
                rows, ftotal, fok = await cloud.trash_children(project, fid)
                if not fok:
                    agg[root]["completa"] = False
                    incomplete.append(fid)
                for r in rows:
                    rid = str(r["id"])
                    isf = r.get("file_type") == 1
                    nm = safe_name(r.get("name") or rid, limit=120)
                    items.append({"project": project, "kind": "trash_folder" if isf else "trash_file", "source_id": rid,
                                  "name": r.get("name"), "parent_id": fid, "rel_path": f"{prefix}/{nm}",
                                  "size": 0 if isf else int(r.get("size") or 0),
                                  "meta": {"deleted_at": r.get("deleted_at"), "suffix": r.get("suffix")}})
                    if isf:
                        queue.put_nowait((rid, root, f"{prefix}/{nm}"))
                    else:
                        agg[root]["arquivos"] += 1
                        agg[root]["bytes"] += int(r.get("size") or 0)
            except Exception:
                agg[root]["completa"] = False
                incomplete.append(fid)
            finally:
                queue.task_done()

    workers = [asyncio.create_task(worker()) for _ in range(max(1, conc))]
    await queue.join()
    for w in workers:
        w.cancel()
    await asyncio.gather(*workers, return_exceptions=True)
    state.upsert_items(items)
    rows_out = []
    for a in agg.values():
        t = _parse_ts(a["apagado_em"])
        a["eliminacao_definitiva"] = (t + timedelta(days=expire)).date().isoformat() if t else ""
        rows_out.append(a)
    rows_out.sort(key=lambda a: (a["eliminacao_definitiva"] or "9999", -a["bytes"]))
    files = sum(a["arquivos"] for a in rows_out)
    size = sum(a["bytes"] for a in rows_out)
    state.kv_set(f"trash:{project}", {"expire_days": expire, "arquivos": files, "bytes": size, "raiz": rows_out,
                                      "pastas_incompletas": len(incomplete)})
    first = next((a["eliminacao_definitiva"] for a in rows_out if a["eliminacao_definitiva"]), "?")
    log(f"  lixeira: {files:,} arquivos, {size / 2**30:.1f} GiB em {len(rows_out)} entradas; retenção {expire} dias; "
        f"primeira eliminação definitiva em {first}; pastas incompletas: {len(incomplete)}")


async def _analyze_waylines(cloud: CloudSource, state: State, project: str, log: Log) -> None:
    wl = await cloud.waylines(project)
    try:
        folders, parents = await cloud.wayline_tree(project)
        state.kv_set(f"wltree:{project}", {"folders": folders})
        log(f"  pastas de rotas: {len(folders)}")
    except FH2Error as exc:  # sem hierarquia, as rotas vão para a pasta padrão do OP, como antes
        folders, parents = {}, {}
        log(f"  pastas de rotas indisponíveis ({str(exc)[:80]}); as rotas irão para a pasta padrão")
    items = []
    for w in wl:
        wid = str(w["id"])
        types = w.get("template_types") or []
        items.append({"project": project, "kind": "wayline", "source_id": wid, "name": w.get("name"),
                      "parent_id": parents.get(wid) or None,
                      "rel_path": f"{safe_name(w.get('name') or wid, limit=100)}__{wid[:8]}.kmz",
                      "size": int(w.get("size") or 0),
                      "meta": {"template_types": types, "update_time": w.get("update_time"),
                               "device_model_key": w.get("device_model_key"),
                               "payload_information": w.get("payload_information")}})
    state.upsert_items(items)
    by: dict[str, int] = {}
    for w in wl:
        t = (w.get("template_types") or ["?"])[0]
        by[t] = by.get(t, 0) + 1
    log(f"  rotas: {len(wl)} ({', '.join(f'{k}={v}' for k, v in sorted(by.items()))})")


async def _analyze_models(cloud: CloudSource, state: State, project: str, log: Log) -> None:
    """Biblioteca de modelos inteira, pasta a pasta (a lista pública /model corta em 10). A lista pública e o mapa
    offline entram como complemento para ids que a biblioteca eventualmente não devolva."""
    found: dict[str, dict] = {}
    paths: dict[str, str] = {}
    incomplete: list[dict] = []
    stack: list[tuple[str, str]] = [("0", "")]
    while stack:
        pid, prefix = stack.pop()
        try:
            rows, total, ok = await cloud.model_children(project, pid)
        except ApiError as exc:
            incomplete.append({"folder": pid, "error": exc.code})
            continue
        if not ok:
            incomplete.append({"folder": pid, "got": len(rows), "declared": total})
        for r in rows:
            rid = str(r["id"])
            if r.get("file_type") == 1:
                stack.append((rid, f"{prefix}{safe_name(r.get('name') or rid, limit=100)}/"))
            elif rid not in found:
                found[rid] = r
                paths[rid] = prefix
    lib = len(found)
    for m in await cloud.models(project):
        found.setdefault(str(m["id"]), m)
    om = await cloud.offline_map(project)
    extra = [str(m["id"]) for m in ((om.get("offline_map") or {}).get("models") or []) if str(m.get("id")) not in found]
    for mid in extra:
        try:
            found[mid] = await cloud.model_detail(project, mid)
        except ApiError as exc:
            log(f"  modelo {mid}: sem detalhe ({exc.code})")
    items = []
    for mid, m in found.items():
        items.append({"project": project, "kind": "model", "source_id": mid, "name": m.get("name"),
                      "rel_path": f"{paths.get(mid, '')}{safe_name(m.get('name') or mid, limit=100)}__{mid}.zip",
                      "size": int(m.get("size") or 0),
                      "meta": {"file_type": m.get("file_type"), "create_at": m.get("create_at"),
                               "update_at": m.get("update_at"), "show_on_map": m.get("show_on_map"),
                               "folder": paths.get(mid, "").rstrip("/"), "from_library": mid in paths}})
    state.upsert_items(items)
    state.kv_set(f"models_incomplete:{project}", incomplete)
    log(f"  modelos: {len(items)} ({lib} da biblioteca; {len(items) - lib} só pela lista pública/mapa offline; "
        f"pastas incompletas: {len(incomplete)})")


async def _analyze_offline_and_areas(cloud: CloudSource, state: State, project: str, areas: bool, offline: bool, log: Log) -> None:
    if offline:
        info = await cloud.offline_map(project)
        state.upsert_items([{"project": project, "kind": "offline_map_info", "source_id": "all", "name": "offline-map", "meta": info}])
        f = await cloud.offline_map_file(project)
        if f.get("url"):
            state.upsert_items([{"project": project, "kind": "offline_map", "source_id": "pkg",
                                 "name": f.get("name") or "offline-map.zip", "rel_path": safe_name(f.get("name") or "offline-map.zip"),
                                 "size": int(f.get("size") or 0), "meta": {"name": f.get("name")}}])
        log(f"  mapa offline: {'pacote ' + (f.get('name') or '') if f.get('url') else 'sem pacote'}")
    if areas:
        fa = await cloud.flight_areas(project)
        state.upsert_items([{"project": project, "kind": "flight_areas", "source_id": "all", "name": "flight-areas",
                             "meta": {"areas": fa}}])
        ff = await cloud.flight_areas_file(project)
        if ff.get("url"):
            state.upsert_items([{"project": project, "kind": "flight_areas_file", "source_id": "geofence",
                                 "name": ff.get("name"), "rel_path": safe_name(ff.get("name") or "geofence.json"),
                                 "size": int(ff.get("size") or 0), "meta": {"checksum": ff.get("checksum")}}])
        log(f"  áreas de voo: {len(fa)}")


async def _analyze_map(cloud: CloudSource, state: State, project: str, log: Log) -> None:
    groups = await cloud.element_groups(project)
    n = sum(len(g.get("elements") or []) for g in groups)
    state.upsert_items([{"project": project, "kind": "map_groups", "source_id": "all", "name": "element-groups",
                         "meta": {"groups": groups}}])
    log(f"  anotações do mapa: {len(groups)} camadas, {n:,} elementos")


async def _tasks_window(cloud: CloudSource, project: str, sn: str, b: int, e: int, out: dict[str, dict]) -> None:
    rows = await cloud.tasks(project, sn, b, e)
    if len(rows) >= 95 and e - b > 3600:  # teto de ~100 por chamada: divide a janela
        mid = (b + e) // 2
        await _tasks_window(cloud, project, sn, b, mid, out)
        await _tasks_window(cloud, project, sn, mid + 1, e, out)
        return
    for r in rows:
        if r.get("uuid"):
            out[r["uuid"]] = {**r, "_dock_sn": sn}


async def _analyze_tasks(cloud: CloudSource, state: State, project: str, since: str, conc: int, log: Log) -> None:
    docks = []
    for d in await cloud.devices(project):
        sn = (d.get("gateway") or {}).get("sn")
        if sn:
            docks.append(sn)
    start = int(datetime.fromisoformat(since).replace(tzinfo=timezone.utc).timestamp())
    now = int(time.time())
    step = 14 * 86400
    sem = asyncio.Semaphore(conc)
    out: dict[str, dict] = {}

    async def win(sn: str, b: int, e: int) -> None:
        async with sem:
            await _tasks_window(cloud, project, sn, b, e, out)

    jobs = [win(sn, b, min(b + step - 1, now)) for sn in docks for b in range(start, now, step)]
    await asyncio.gather(*jobs)
    items, tracks = [], []
    for u, t in out.items():
        items.append({"project": project, "kind": "task", "source_id": u, "name": t.get("name"), "meta": t})
        tracks.append({"project": project, "kind": "track", "source_id": u, "name": t.get("name"),
                       "rel_path": f"{u}.json", "meta": {"dock_sn": t["_dock_sn"], "begin_at": t.get("begin_at")}})
    state.upsert_items(items)
    state.upsert_items(tracks)
    log(f"  histórico: {len(items):,} tasks em {len(docks)} docks desde {since}")


async def analyze_project(cloud: CloudSource, state: State, proj: dict, *, groups: tuple[str, ...], conc: int,
                          since: str, log: Log) -> None:
    uuid = proj["uuid"]
    name = proj.get("name") or uuid
    state.set_project(uuid, name, meta=proj)
    log(f"Projeto {name}")
    if "meta" in groups:
        devs = await cloud.devices(uuid)
        state.upsert_items([{"project": uuid, "kind": "project_meta", "source_id": "all", "name": name, "meta": proj},
                            {"project": uuid, "kind": "devices", "source_id": "all", "name": "devices", "meta": {"devices": devs}}])
        try:
            ar = await cloud.auto_record(uuid)
            state.upsert_items([{"project": uuid, "kind": "auto_record", "source_id": "all", "name": "auto-record", "meta": ar or {}}])
        except ApiError:
            pass
        log(f"  dispositivos: {len(devs)}")
    steps = []
    if "waylines" in groups:
        steps.append(_analyze_waylines(cloud, state, uuid, log))
    if "models" in groups:
        steps.append(_analyze_models(cloud, state, uuid, log))
    if "map" in groups:
        steps.append(_analyze_map(cloud, state, uuid, log))
    if "areas" in groups or "offline" in groups:
        steps.append(_analyze_offline_and_areas(cloud, state, uuid, "areas" in groups, "offline" in groups, log))
    if "tasks" in groups:
        steps.append(_analyze_tasks(cloud, state, uuid, since, conc, log))
    if "media" in groups:
        steps.append(_analyze_media(cloud, state, uuid, conc, log))
    if "trash" in groups:
        steps.append(_analyze_trash(cloud, state, uuid, conc, log))
    results = await asyncio.gather(*steps, return_exceptions=True)
    for r in results:
        if isinstance(r, Exception):
            log(f"  ERRO: {r}")
