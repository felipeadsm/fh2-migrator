"""Relatório de análise/verificação (JSON + Markdown). Sem credenciais, sem URLs assinadas."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .human import human_bytes, human_duration
from .state import State

KIND_LABEL = {
    "media_folder": "Pastas de mídia", "media_file": "Fotos/vídeos/arquivos", "wayline": "Rotas (KMZ)",
    "model": "Modelos 3D/2D", "offline_map": "Mapa offline (pacote)", "flight_areas_file": "Geofence (arquivo)",
    "flight_areas": "Áreas de voo (JSON)", "map_groups": "Anotações do mapa (JSON)", "task": "Histórico de tasks",
    "track": "Trilhas voadas", "devices": "Dispositivos", "project_meta": "Metadados do projeto",
    "auto_record": "Config. de gravação", "offline_map_info": "Mapa offline (info)",
    "trash_file": "Lixeira: arquivos", "trash_folder": "Lixeira: pastas",
}


def inventory_rows(state: State) -> list[dict]:
    names = {p["source_uuid"]: p["name"] for p in state.projects()}
    rows = []
    for r in state.totals():
        rows.append({"project": names.get(r["project"], r["project"]), "kind": r["kind"],
                     "label": KIND_LABEL.get(r["kind"], r["kind"]), "items": r["n"], "bytes": r["bytes"],
                     "dl_done": r["dl_done"] or 0, "dl_failed": r["dl_failed"] or 0,
                     "up_done": r["up_done"] or 0, "up_failed": r["up_failed"] or 0,
                     "excluded": r["excluded"] or 0})
    return rows


def trash_summary(state: State) -> list[dict]:
    """Resumo da lixeira por projeto (o que será eliminado de vez e quando). Vem do inventário, sem rede."""
    out = []
    for p in state.projects():
        t = state.kv_get(f"trash:{p['source_uuid']}")
        if not t:
            continue
        due = [a for a in t["raiz"] if a["eliminacao_definitiva"]]
        out.append({"project": p["name"], "arquivos": t["arquivos"], "bytes": t["bytes"], "retencao_dias": t["expire_days"],
                    "entradas": len(t["raiz"]), "primeira_eliminacao": due[0]["eliminacao_definitiva"] if due else "",
                    "bytes_por_data": _bytes_by_date(t["raiz"])})
    return out


def _bytes_by_date(raiz: list[dict]) -> dict:
    d: dict[str, int] = {}
    for a in raiz:
        k = a["eliminacao_definitiva"] or "sem data"
        d[k] = d.get(k, 0) + int(a["bytes"])
    return d


def build(state: State, est: dict, extra: dict | None = None) -> dict:
    return {"generated_at": datetime.now().isoformat(timespec="seconds"), "inventory": inventory_rows(state),
            "estimate": est, "lixeira": trash_summary(state), **(extra or {})}


def to_markdown(rep: dict) -> str:
    L = [f"# Relatório FH2 — {rep['generated_at']}", "", "## Inventário", "",
         "| Projeto | Tipo | Itens | Volume | Baixados | Enviados |", "|---|---|---:|---:|---:|---:|"]
    for r in rep["inventory"]:
        L.append(f"| {r['project']} | {r['label']} | {r['items']:,} | {human_bytes(r['bytes'])} | "
                 f"{r['dl_done']:,} | {r['up_done']:,} |")
    e = rep.get("estimate")
    if e:
        r = e["rates"]
        L += ["", "## Estimativa de tempo", "",
              f"- Download restante: **{e['download']['files']:,} arquivos / {human_bytes(e['download']['bytes'])}** "
              f"→ **{human_duration(e['download']['seconds'])}** "
              f"(vazão {human_bytes(r['download_bps'])}/s, {'medida' if r['download_measured'] else 'ASSUMIDA'})",
              f"- Upload restante: **{e['upload']['files']:,} arquivos / {human_bytes(e['upload']['bytes'])}** "
              f"→ **{human_duration(e['upload']['seconds'])}** (vazão {human_bytes(r['upload_bps'])}/s, {r['upload_source']})",
              f"- Duas fases (baixar tudo, depois enviar): **{human_duration(e['two_phase_seconds'])}**",
              f"- Streaming (baixar e enviar em paralelo): **{human_duration(e['stream_seconds'])}**"]
        if "disk" in e:
            d = e["disk"]
            L.append(f"- Disco: {human_bytes(d['free_bytes'])} livres; duas fases precisam de ~{human_bytes(d['needed_two_phase_bytes'])} "
                     f"→ {'OK' if d['enough_two_phase'] else '**INSUFICIENTE**'}")
    if rep.get("lixeira"):
        L += ["", "## Lixeira (eliminação definitiva automática)", ""]
        for t in rep["lixeira"]:
            L.append(f"- **{t['project']}**: {t['arquivos']:,} arquivos / {human_bytes(t['bytes'])} em {t['entradas']:,} entradas; "
                     f"retenção {t['retencao_dias']} dias; primeira eliminação definitiva em **{t['primeira_eliminacao'] or '?'}**")
            for dt, b in sorted(t["bytes_por_data"].items())[:12]:
                L.append(f"    - {dt}: {human_bytes(b)}")
    for sec, key in (("Verificação", "verify"),):
        if rep.get(key):
            L += ["", f"## {sec}", "", "```json", json.dumps(rep[key], indent=2, ensure_ascii=False, default=str), "```"]
    return "\n".join(L) + "\n"


def write(rep: dict, report_dir: Path, prefix: str) -> tuple[Path, Path]:
    report_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    j, m = report_dir / f"{prefix}-{ts}.json", report_dir / f"{prefix}-{ts}.md"
    j.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    m.write_text(to_markdown(rep), encoding="utf-8")
    return j, m


# ---- listas para avaliação humana (CSV) -------------------------------------------------------------
FILE_LIST_KINDS = ("media_file", "wayline", "model", "offline_map", "flight_areas_file")


def folder_stats(state: State, project: str) -> list[dict]:
    """Por pasta de mídia: arquivos diretos, arquivos totais (com subpastas) e bytes totais."""
    direct: dict[str, list[int]] = {}
    for r in state.query("SELECT rel_path, size FROM items WHERE project=? AND kind='media_file'", (project,)):
        folder = (r["rel_path"] or "").rpartition("/")[0]
        direct.setdefault(folder, []).append(int(r["size"] or 0))
    folders = [r["rel_path"] for r in state.query("SELECT rel_path FROM items WHERE project=? AND kind='media_folder'", (project,))]
    stats = {f: {"pasta": f, "profundidade": f.count("/") + 1, "arquivos_diretos": 0, "arquivos_total": 0, "bytes_total": 0}
             for f in set(folders) | set(direct) - {""}}
    for folder, sizes in direct.items():
        if folder == "":
            continue
        parts = folder.split("/")
        stats[folder]["arquivos_diretos"] += len(sizes)
        for i in range(1, len(parts) + 1):  # soma na pasta e em todos os ancestrais
            s = stats.setdefault("/".join(parts[:i]), {"pasta": "/".join(parts[:i]), "profundidade": i, "arquivos_diretos": 0,
                                                         "arquivos_total": 0, "bytes_total": 0})
            s["arquivos_total"] += len(sizes)
            s["bytes_total"] += sum(sizes)
    return sorted(stats.values(), key=lambda s: s["bytes_total"], reverse=True)


def write_lists(state: State, report_dir: Path) -> list[Path]:
    """Um CSV de itens e um CSV de pastas por projeto. Só nomes/tamanhos — nunca credenciais nem URLs."""
    import csv

    from .paths import safe_name

    report_dir.mkdir(parents=True, exist_ok=True)
    out: list[Path] = []
    for p in state.projects():
        base = safe_name(p["name"] or p["source_uuid"]).replace(" ", "_")
        items = report_dir / f"itens-{base}.csv"
        with items.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["tipo", "id", "nome", "caminho_relativo", "tamanho_bytes", "criado_em", "baixado", "enviado"])
            q = ("SELECT kind, source_id, name, rel_path, size, meta, dl_status, up_status FROM items WHERE project=? AND kind IN (%s) "
                 "ORDER BY kind, rel_path" % ",".join("?" * len(FILE_LIST_KINDS)))
            for r in state.query(q, (p["source_uuid"], *FILE_LIST_KINDS)):
                meta = json.loads(r["meta"] or "{}")
                w.writerow([KIND_LABEL.get(r["kind"], r["kind"]), r["source_id"], r["name"], r["rel_path"], r["size"],
                            meta.get("create_at") or meta.get("update_time") or "", r["dl_status"], r["up_status"]])
        out.append(items)
        folders = report_dir / f"pastas-{base}.csv"
        with folders.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["pasta", "profundidade", "arquivos_diretos", "arquivos_total", "bytes_total", "tamanho"])
            for s in folder_stats(state, p["source_uuid"]):
                w.writerow([s["pasta"], s["profundidade"], s["arquivos_diretos"], s["arquivos_total"], s["bytes_total"],
                            human_bytes(s["bytes_total"])])
        out.append(folders)
        t = state.kv_get(f"trash:{p['source_uuid']}")
        if t and t["raiz"]:
            tr = report_dir / f"lixeira-{base}.csv"
            with tr.open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["nome", "tipo", "apagado_em", "eliminacao_definitiva", "arquivos", "bytes", "tamanho", "completa"])
                for a in t["raiz"]:
                    w.writerow([a["nome"], a["tipo"], a["apagado_em"], a["eliminacao_definitiva"], a["arquivos"], a["bytes"],
                                human_bytes(a["bytes"]), "sim" if a["completa"] else "nao"])
            out.append(tr)
    return out
