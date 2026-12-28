"""Importa pontos de um CSV como anotações de mapa no OP (postes, torres, marcos, equipamentos...).

O planejamento é local (sem rede). O envio escreve no OP e só roda por ``fh2mig points`` sem ``--dry-run``, depois da
confirmação do lote. Cada ponto criado é registrado em ``kv`` (``<lote>:<projeto>:<nome>``): repetir não duplica."""
from __future__ import annotations

import csv
from collections import Counter
from pathlib import Path

from ..errors import ConfigError, FH2Error
from ..names import norm

FIELDS = ("name", "lat", "lon", "alt", "layer", "color", "icon", "desc")
REQUIRED = ("name", "lat", "lon")
DEFAULT_COLOR, DEFAULT_ICON = "#2D8CF0", 0


def parse_columns(raw: str | None) -> dict[str, str]:
    """'name=ID,lat=LATITUDE' -> campo: coluna do CSV. O que não é citado usa o próprio nome do campo."""
    out = {f: f for f in FIELDS}
    for part in (raw or "").split(","):
        if not part.strip():
            continue
        field, _, col = (x.strip() for x in part.partition("="))
        if field not in FIELDS or not col:
            raise ConfigError(f"--columns inválido perto de {part.strip()!r}: use campo=coluna, com campo em {', '.join(FIELDS)}")
        out[field] = col
    return out


def _num(v: str | None) -> float | None:
    v = (v or "").strip()
    return float(v.replace(",", ".")) if v else None


def split_layer(path: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in path.split("/") if p.strip())


def layer_tree(groups: list[dict]) -> dict[tuple[str | None, str], str]:
    """{(id da camada pai ou None, nome normalizado): id} das camadas do OP."""
    return {(str(g["pid"]) if g.get("pid") else None, norm(str(g.get("name", "")))): str(g["id"]) for g in groups}


def element_names(groups: list[dict]) -> set[str]:
    return {norm(str(e.get("name") or "")) for g in groups for e in g.get("elements") or []}


def plan_points(csv_path: Path, known: set[str], *, columns: dict[str, str] | None = None,
                default_layer: str = "Pontos") -> dict:
    """Lê o CSV (separador ',' ou ';') e devolve {'rows', 'skipped', 'por_camada'}. ``known``: nomes já na Cloud."""
    cols = columns or parse_columns(None)
    rows, skipped, seen = [], Counter(), set()
    with csv_path.open(encoding="utf-8-sig", newline="") as f:
        header = f.readline()
        f.seek(0)
        reader = csv.DictReader(f, delimiter=";" if header.count(";") > header.count(",") else ",")
        missing = [cols[k] for k in REQUIRED if cols[k] not in (reader.fieldnames or [])]
        if missing:
            raise ConfigError(f"CSV sem as colunas {missing}; colunas encontradas: {reader.fieldnames}. Use --columns.")
        for r in reader:
            get = lambda k: (r.get(cols[k]) or "").strip()  # noqa: B023,E731
            name = get("name")
            if not name:
                skipped["sem nome"] += 1
                continue
            if norm(name) in known:
                skipped["já existe na Cloud"] += 1
                continue
            if norm(name) in seen:
                skipped["nome repetido no CSV"] += 1
                continue
            try:
                lat, lon, alt = _num(get("lat")), _num(get("lon")), _num(get("alt"))
                icon = int(get("icon") or DEFAULT_ICON)
            except ValueError:
                skipped["número inválido"] += 1
                continue
            if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
                skipped["coordenada ausente ou inválida"] += 1
                continue
            layer = split_layer(get("layer")) or split_layer(default_layer)
            if not layer:
                raise ConfigError("camada vazia: informe --layer ou a coluna layer")
            seen.add(norm(name))
            rows.append({"name": name, "lat": lat, "lon": lon, "alt": alt, "layer": layer, "desc": get("desc"),
                         "color": get("color") or DEFAULT_COLOR, "icon": icon})
    return {"rows": rows, "skipped": dict(skipped), "por_camada": dict(Counter("/".join(r["layer"]) for r in rows))}


def element_body(row: dict) -> dict:
    """Ponto no formato de anotação do FH2. Sem altitude no CSV: Z=0 preso ao terreno (clampToGround)."""
    clamp = row["alt"] is None
    props = {"IsTransparent": False, "clampToGround": clamp, "is3d": False, "color": row["color"], "icon": row["icon"]}
    return {"name": row["name"], "desc": row["desc"],
            "resource": {"type": 0, "content": {"type": "Feature", "properties": props, "geometry": {
                "type": "Point", "coordinates": [row["lon"], row["lat"], 0 if clamp else row["alt"]]}}}}


async def ensure_layer(op, ws: str, tree: dict, path: tuple[str, ...]) -> str:
    """Id da camada no fim do caminho, criando só o que falta."""
    pid = None
    for name in path:
        key = (pid, norm(name))
        if key not in tree:
            tree[key] = await op.map_group(ws, name, pid)
        pid = tree[key]
    return str(pid)


def _key(batch: str, project: str, row: dict) -> str:
    return f"{batch}:{project}:{row['name']}"


async def send_points(op, state, ws: str, project: str, rows: list[dict], *, batch: str = "points") -> dict:
    """Cria os pontos que não estão no estado nem no OP (pelo nome). Uma falha não interrompe o lote."""
    groups = await op.map_groups(ws)
    tree, on_op = layer_tree(groups), element_names(groups)
    out: dict = {"enviados": 0, "ja_existiam": 0, "falhas": 0, "erros": []}
    for r in rows:
        if state.kv_get(_key(batch, project, r)) or norm(r["name"]) in on_op:
            out["ja_existiam"] += 1
            continue
        try:
            dest = await op.map_element(ws, await ensure_layer(op, ws, tree, r["layer"]), element_body(r))
        except FH2Error as exc:
            out["falhas"] += 1
            if len(out["erros"]) < 5:
                out["erros"].append(f"{r['name']}: {exc}")
            continue
        state.kv_set(_key(batch, project, r), dest or "ok")
        out["enviados"] += 1
    return out


async def relocate_points(op, state, ws: str, project: str, rows: list[dict], *, batch: str = "points",
                          limit: int | None = None, chunk: int = 200) -> dict:
    """Move para a camada do CSV os pontos que ESTE lote criou (id no estado). Não toca em nenhum outro elemento."""
    groups = await op.map_groups(ws)
    tree = layer_tree(groups)
    where = {str(e["id"]): str(g["id"]) for g in groups for e in g.get("elements") or []}
    out = {"movidos": 0, "ja_no_lugar": 0, "sem_registro_ou_ausente_no_op": 0}
    moves: dict[str, list[str]] = {}
    planned = 0
    for r in rows:
        eid = str(state.kv_get(_key(batch, project, r)) or "")
        if eid not in where:
            out["sem_registro_ou_ausente_no_op"] += 1
            continue
        if limit is not None and planned >= limit:
            break
        target = await ensure_layer(op, ws, tree, r["layer"])
        if where[eid] == target:
            out["ja_no_lugar"] += 1
            continue
        moves.setdefault(target, []).append(eid)
        planned += 1
    for target, ids in moves.items():
        for i in range(0, len(ids), chunk):
            await op.map_move(ws, target, ids[i:i + chunk])
            out["movidos"] += len(ids[i:i + chunk])
    return out
