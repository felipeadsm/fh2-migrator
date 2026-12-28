"""Fase de verificação e relatório — SOMENTE LEITURA (não escreve na Cloud nem no OP)."""
from __future__ import annotations

import asyncio

import hashlib
import json
import random
from pathlib import Path

from ..cloud import CloudSource
from ..errors import FH2Error
from ..names import sibling_names
from ..onprem import OnPrem
from ..paths import resolve_path
from ..redact import scrub
from ..state import FILE_KINDS, State


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def verify_local(state: State, root: Path, *, deep: bool, sample: int = 200) -> dict:
    rows = state.query(f"SELECT key,kind,size,local_path,sha256 FROM items WHERE dl_status='done' "
                       f"AND kind IN ({','.join('?' * len(FILE_KINDS))}) AND local_path IS NOT NULL", FILE_KINDS)
    missing, wrong_size, hash_bad = [], [], []
    for r in rows:
        p = resolve_path(root, r["local_path"])
        if not p.is_file():
            missing.append(r["key"])
        elif r["size"] and r["kind"] != "track" and p.stat().st_size != r["size"]:
            wrong_size.append({"key": r["key"], "esperado": r["size"], "no_disco": p.stat().st_size})
    pool = [r for r in rows if r["sha256"] and resolve_path(root, r["local_path"]).is_file()]
    picked = pool if deep else random.sample(pool, min(sample, len(pool)))
    for r in picked:
        if _sha(resolve_path(root, r["local_path"])) != r["sha256"]:
            hash_bad.append(r["key"])
    return {"arquivos_baixados": len(rows), "ausentes": len(missing), "tamanho_divergente": len(wrong_size),
            "sha256_conferidos": len(picked), "sha256_divergentes": len(hash_bad),
            "exemplos_ausentes": missing[:10], "exemplos_tamanho": wrong_size[:10], "exemplos_hash": hash_bad[:10]}


def failures(state: State, secrets: tuple[str, ...]) -> dict:
    out = {}
    for phase, col in (("download", "dl"), ("upload", "up")):
        rows = state.query(f"SELECT kind, {col}_error AS e, COUNT(*) n FROM items WHERE {col}_status='failed' "
                           f"GROUP BY kind, {col}_error ORDER BY n DESC LIMIT 15")
        out[phase] = [{"tipo": r["kind"], "ocorrencias": r["n"], "erro": scrub(r["e"], secrets)} for r in rows]
    return out


async def verify_source(cloud: CloudSource, state: State) -> dict:
    """Compara a Cloud de agora com o inventário da análise (deriva = itens criados/removidos desde então)."""
    out = {}
    for p in state.projects():
        uid = p["source_uuid"]
        entry = {}
        try:
            _, total = await cloud.media_page(uid, 1, 1)
            was = state.kv_get(f"media_total:{uid}")
            entry["midia"] = {"na_analise": was, "agora": total, "diferenca": None if was is None else total - was}
            wl = len(await cloud.waylines(uid))
            wl_was = state.query("SELECT COUNT(*) n FROM items WHERE project=? AND kind='wayline'", (uid,))[0]["n"]
            entry["rotas"] = {"na_analise": wl_was, "agora": wl, "diferenca": wl - wl_was}
        except FH2Error as exc:
            entry["erro"] = scrub(exc)
        out[p["name"] or uid] = entry
    return out


def _vertices(coords) -> list[list[float]]:
    """Achata as coordenadas de ponto, linha ou polígono numa lista de [lon, lat, (alt)]."""
    if isinstance(coords, (list, tuple)) and coords and all(isinstance(v, (int, float)) for v in coords):
        return [list(coords)]
    out: list[list[float]] = []
    if isinstance(coords, (list, tuple)):
        for c in coords:
            out.extend(_vertices(c))
    return out


def _z_and_clamp(resource: dict | None) -> tuple[list[float | None], bool | None]:
    content = (resource or {}).get("content") or {}
    verts = _vertices((content.get("geometry") or {}).get("coordinates"))
    clamp = (content.get("properties") or {}).get("clampToGround")
    return [float(v[2]) if len(v) > 2 and v[2] is not None else None for v in verts], clamp


MAP_CSV_FIELDS = ("camada", "nome", "tipo", "id_origem", "id_op", "situacao", "alt_origem_m", "alt_op_m",
                  "dif_op_menos_origem_m", "clamp_to_ground", "vertices_origem", "vertices_op")


async def verify_map(op: OnPrem, state: State, project: str, ws: str, *, tol: float = 0.5, max_examples: int = 15,
                     csv_path: Path | None = None) -> dict:
    """Confere as anotações no OP contra o snapshot da origem. SOMENTE LEITURA (um GET das camadas).
    Casa por id do destino registrado no estado. Informa o que não tem par, o que não tem registro e, para cada
    elemento, a diferença de altitude (OP − origem) com o clampToGround. Nada é corrigido nem reenviado.
    Diferença de altitude NÃO é falha do migrador: o payload preserva Z e clampToGround (ver upload.up_map_groups)."""
    row = state.query("SELECT meta FROM items WHERE project=? AND kind='map_groups'", (project,))
    groups = (json.loads(row[0]["meta"] or "{}").get("groups") or []) if row else []
    if not groups:
        return {"aviso": "sem anotações no estado"}
    op_groups = await op.map_groups(ws)
    op_els = {str(e["id"]): (g, e) for g in op_groups for e in g.get("elements") or []}
    claimed: set[str] = set()
    counts = {"sem_registro_no_estado": 0, "sem_par_no_op": 0, "sem_z": 0, "igual": 0, "divergente": 0, "sem_dest_id": 0}
    per_layer: dict[str, dict] = {}
    by_type: dict[int, dict] = {}
    buckets: dict[int, int] = {}
    ex: dict[str, list] = {"sem_par": [], "sem_registro": [], "sem_z": [], "divergentes_fora_do_padrao": []}
    rows: list[dict] = []
    for g in groups:
        for el in g.get("elements") or []:
            res = el.get("resource") or {}
            t = res.get("type")
            lay = per_layer.setdefault(str(g.get("name")), {"origem": 0, "no_op": 0})
            lay["origem"] += 1
            tt = by_type.setdefault(t, {"origem": 0, "no_op": 0, "divergentes": 0, "sem_z": 0})
            tt["origem"] += 1
            dest = state.kv_get(f"map:{project}:e:{el['id']}")
            base = {"camada": g.get("name"), "nome": el.get("name"), "tipo": t, "id_origem": el["id"], "id_op": dest or ""}
            if not dest:
                counts["sem_registro_no_estado"] += 1  # não enviado (ou ignorado por tipo): não é falha de destino
                ex["sem_registro"].append(f"{g.get('name')} / {el.get('name')}")
                rows.append({**base, "situacao": "sem_registro_no_estado"})
                continue
            if dest == "ok":  # o OP não devolveu id na época: não dá para casar por id
                counts["sem_dest_id"] += 1
                rows.append({**base, "situacao": "sem_id_de_destino_no_estado"})
                continue
            hit = op_els.get(str(dest))
            if not hit:
                counts["sem_par_no_op"] += 1
                ex["sem_par"].append(f"{g.get('name')} / {el.get('name')}")
                rows.append({**base, "situacao": "sem_par_no_op"})
                continue
            claimed.add(str(dest))
            lay["no_op"] += 1
            tt["no_op"] += 1
            zs, clamp = _z_and_clamp(res)
            zo, _ = _z_and_clamp(hit[1].get("resource"))
            pairs = [(a, b) for a, b in zip(zs, zo) if a is not None and b is not None] if len(zs) == len(zo) else []
            if not pairs:
                counts["sem_z"] += 1
                tt["sem_z"] += 1
                ex["sem_z"].append(f"{g.get('name')} / {el.get('name')}")
                rows.append({**base, "situacao": "sem_z_ou_vertices_diferentes", "clamp_to_ground": clamp,
                             "vertices_origem": len(zs), "vertices_op": len(zo)})
                continue
            diff = sum(b - a for a, b in pairs) / len(pairs)
            a0 = sum(a for a, _ in pairs) / len(pairs)
            b0 = sum(b for _, b in pairs) / len(pairs)
            ok = abs(diff) <= tol
            counts["igual" if ok else "divergente"] += 1
            if not ok:
                tt["divergentes"] += 1
                buckets[round(diff)] = buckets.get(round(diff), 0) + 1
            rows.append({**base, "situacao": "igual" if ok else "divergente", "alt_origem_m": round(a0, 4),
                         "alt_op_m": round(b0, 4), "dif_op_menos_origem_m": round(diff, 4), "clamp_to_ground": clamp,
                         "vertices_origem": len(zs), "vertices_op": len(zo)})
    # o desvio dominante é o sistemático do OP; o que foge dele merece olhar à parte
    dom = max(buckets, key=buckets.get) if buckets else None
    outliers = [r for r in rows if r["situacao"] == "divergente" and dom is not None
                and abs(float(r["dif_op_menos_origem_m"]) - dom) > 1.0]
    ex["divergentes_fora_do_padrao"] = [f"{r['camada']} / {r['nome']}: {r['dif_op_menos_origem_m']:+} m (clamp={r['clamp_to_ground']})"
                                        for r in outliers]
    extra = [(g.get("name"), e.get("name")) for gid, (g, e) in op_els.items() if gid not in claimed]
    if csv_path:
        import csv
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, MAP_CSV_FIELDS)
            w.writeheader()
            w.writerows(rows)
    problems = bool(counts["sem_par_no_op"])
    return {"ok": not problems, "tolerancia_m": tol, "elementos_na_origem": sum(v["origem"] for v in per_layer.values()),
            "elementos_no_op_casados": len(claimed), "contagens": counts,
            "por_tipo": {str(k): v for k, v in by_type.items()},
            "camadas_com_falta": {k: v for k, v in per_layer.items() if v["no_op"] < v["origem"]},
            "desvio_de_altitude_m_arredondado_(n)": {str(k): v for k, v in sorted(buckets.items())},
            "desvio_dominante_m": dom, "divergentes_fora_do_padrao": len(outliers),
            "elementos_no_op_sem_origem_(informativo)": len(extra),
            "exemplos": {k: v[:max_examples] for k, v in ex.items()} | {"a_mais_no_op": extra[:max_examples]},
            "csv": str(csv_path) if csv_path else None,
            "nota": "Z e clampToGround saem do migrador como vieram do snapshot; diferença de altitude vem do OP."}


async def verify_dest(op: OnPrem, state: State, report_dir: Path | None = None) -> dict:
    out = {}
    for p in state.projects():
        if not p["dest_uuid"]:
            out[p["name"]] = {"aviso": "projeto ainda não existe no destino"}
            continue
        uid, ws = p["source_uuid"], p["dest_uuid"]
        try:
            sent = state.query("SELECT kind, COUNT(*) n FROM items WHERE project=? AND up_status='done' "
                               "AND kind IN ('media_file','media_folder','wayline') GROUP BY kind", (uid,))
            sent_d = {r["kind"]: r["n"] for r in sent}
            out[p["name"]] = {
                "midia_no_op": await op.media_total(ws),
                "midia_enviada_(arquivos+pastas)": sent_d.get("media_file", 0) + sent_d.get("media_folder", 0),
                "rotas_no_op": await op.wayline_total(ws), "rotas_enviadas": sent_d.get("wayline", 0),
                "arvore": await verify_tree(op, state, uid, ws),
                "anotacoes": await verify_map(op, state, uid, ws, csv_path=(
                    report_dir / f"anotacoes-{p['name'] or uid}.csv".replace("/", "-") if report_dir else None))}
        except FH2Error as exc:
            out[p["name"]] = {"erro": scrub(exc)}
    return out


async def verify_tree(op: OnPrem, state: State, project: str, ws: str, conc: int = 4, max_examples: int = 15) -> dict:
    """Compara a árvore de mídia do OP com o que foi enviado: cada pasta criada existe, está no lugar certo, e tem
    a quantidade e os bytes de arquivos enviados. Casa por id do destino (o OP pode renomear). Somente leitura.
    Arquivos além do esperado no OP são só informados (podem ser conteúdo que já existia lá)."""
    folders = {r["source_id"]: r for r in state.query(
        "SELECT source_id, parent_id, name, rel_path, dest_id FROM items WHERE project=? AND kind='media_folder' "
        "AND up_status='done' AND dest_id IS NOT NULL", (project,))}
    eff = sibling_names(state, project)
    exp: dict[str, dict] = {"0": {"rel": "(raiz)", "name": None, "parent": None, "files": 0, "bytes": 0}}
    for r in folders.values():
        par = folders.get(r["parent_id"]) if r["parent_id"] else None
        exp[str(r["dest_id"])] = {"rel": r["rel_path"], "name": eff.get(r["source_id"], r["name"]), "files": 0, "bytes": 0,
                                  "parent": str(par["dest_id"]) if par else "0"}
    sent = 0
    for r in state.query("SELECT parent_id, size FROM items WHERE project=? AND kind='media_file' AND up_status='done'", (project,)):
        par = folders.get(r["parent_id"]) if r["parent_id"] else None
        key = str(par["dest_id"]) if par else "0"
        if key in exp:
            exp[key]["files"] += 1
            exp[key]["bytes"] += int(r["size"] or 0)
            sent += 1
    found: dict[str, dict] = {}
    incomplete: list[str] = []
    ignored = 0
    queue: asyncio.Queue = asyncio.Queue()
    queue.put_nowait("0")

    async def worker() -> None:
        nonlocal ignored
        while True:
            fid = await queue.get()
            try:
                rows, _, ok = await op.media_children(ws, fid)
                files = nbytes = 0
                for r in rows:
                    pid = (r.get("p_infos") or {}).get("pid")
                    if pid is not None and str(pid) != fid and not (fid == "0" and not pid):
                        ignored += 1  # o OP não respeitou parent_id: esta listagem não é confiável
                        continue
                    if r.get("file_type") == 1:
                        found[str(r["id"])] = {"name": r.get("name"), "parent": fid}
                        queue.put_nowait(str(r["id"]))
                    else:
                        files += 1
                        nbytes += int(r.get("size") or 0)
                found.setdefault(fid, {})["files"], found[fid]["bytes"] = files, nbytes
                if not ok:
                    incomplete.append(exp.get(fid, {}).get("rel") or fid)
            except FH2Error as exc:
                incomplete.append(f"{exp.get(fid, {}).get('rel') or fid}: {scrub(exc)}")
            finally:
                queue.task_done()

    workers = [asyncio.create_task(worker()) for _ in range(max(1, conc))]
    await queue.join()
    for w in workers:
        w.cancel()
    missing, moved, renamed, short, extra, size_off = [], [], [], [], [], []
    for did, e in exp.items():
        f = found.get(did)
        if did != "0" and f is None:
            missing.append(e["rel"])
            continue
        if did != "0":
            if f["parent"] != e["parent"]:
                moved.append(e["rel"])
            if e["name"] and f.get("name") != e["name"]:
                renamed.append(f"{e['name']} -> {f.get('name')}")
        nf, nb = f.get("files", 0), f.get("bytes", 0)
        if nf < e["files"]:
            short.append(f"{e['rel']}: esperados {e['files']}, no OP {nf}")
        elif nf > e["files"]:
            extra.append(f"{e['rel']}: {nf - e['files']} a mais")
        elif nb != e["bytes"]:
            size_off.append(f"{e['rel']}: bytes esperados {e['bytes']}, no OP {nb}")
    problems = bool(missing or moved or short or size_off or incomplete or ignored)
    return {"ok": not problems, "pastas_esperadas": len(exp) - 1, "arquivos_enviados": sent,
            "pastas_ausentes": len(missing), "pastas_fora_do_lugar": len(moved), "pastas_renomeadas_pelo_op": len(renamed),
            "pastas_com_arquivos_faltando": len(short), "pastas_com_bytes_diferentes": len(size_off),
            "pastas_com_arquivos_a_mais_(informativo)": len(extra), "listagens_incompletas": len(incomplete),
            "listagens_que_ignoraram_parent_id": ignored,
            "exemplos": {"ausentes": missing[:max_examples], "fora_do_lugar": moved[:max_examples],
                         "renomeadas": renamed[:max_examples], "faltando": short[:max_examples],
                         "bytes": size_off[:max_examples], "a_mais": extra[:max_examples],
                         "incompletas": incomplete[:max_examples]}}
