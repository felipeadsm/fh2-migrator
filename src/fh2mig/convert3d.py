"""Conversão de modelos 3D da Cloud para 3D Tiles, o único formato 3D que o OP processa.

A Cloud guarda o modelo em vários formatos de exportação do DJI Terra (obj, ply, normal_ply, osgb, b3dm, pnts...).
O OP só aceita pacotes 3D Tiles (`terra_b3dms/` ou `terra_pnts/` com `tileset.json`): qualquer outro conteúdo
termina em code 221005 mesmo com o zip íntegro. Este módulo converte o que dá:

    obj, ply          malha com textura  -> b3dm   (um tile por bloco do Terra)
    normal_ply        nuvem de pontos    -> pnts   (posição + RGB; as normais não vão)
    osgb              sem conversor (as texturas ficam embutidas no formato OSG e não saem)
    b3dm, b3dms, pnts já é 3D Tiles: segue como está

O georreferenciamento vem do próprio pacote (metadata.xml: SRS + origem; sfm_geo_desc.json: ENU + lat/lon/alt de
referência). NENHUMA correção de altura é feita: a altura gravada no arquivo é a que vai para o OP.

Dependências pesadas (numpy, trimesh, pyproj, pillow) são opcionais: `pip install -e ".[convert3d]"`.
"""
from __future__ import annotations

import json
import math
import re
import shutil
import struct
import tempfile
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from .errors import FH2Error

GEOMETRIC_ERROR = 2.0          # valor validado no OP real (tile único; o Terra gera pirâmide de LOD)
POINTS_PER_TILE = 2_000_000    # nuvem maior que isso vira vários tiles pnts
DEFAULT_MAX_MIB = 4096         # acima disso a conversão (que carrega o modelo em memória) é recusada

KINDS_CONVERTIBLE = ("obj", "ply", "normal_ply")
_MARKERS = (  # ordem importa: terra_ply_with_normals antes de terra_ply
    ("3dtiles", re.compile(r"(^|/)terra_(b3dms|pnts)/tileset\.json$", re.I)),
    ("obj", re.compile(r"(^|/)terra_obj/", re.I)),
    ("normal_ply", re.compile(r"(^|/)terra_ply_with_normals/", re.I)),
    ("ply", re.compile(r"(^|/)terra_ply/", re.I)),
    ("osgb", re.compile(r"(^|/)terra_osgbs?/", re.I)),
)


class ConvertError(FH2Error):
    """Modelo que não dá para converter (formato sem conversor, metadados ausentes, grande demais...)."""


def _need_libs():
    try:
        import numpy as np
        import trimesh
        from pyproj import Transformer
    except ImportError as exc:  # pragma: no cover - depende do ambiente
        raise ConvertError("conversão 3D indisponível: instale as dependências (pip install -e '.[convert3d]') "
                           "ou use o serviço fh2mig-3d do docker compose") from exc
    return np, trimesh, Transformer


def classify(path: Path) -> str:
    """Formato do pacote pelo conteúdo do zip: obj, ply, normal_ply, osgb, 3dtiles, tif ou desconhecido."""
    try:
        with path.open("rb") as f:
            head = f.read(4)
    except OSError:
        return "desconhecido"
    if head in (b"II*\x00", b"MM\x00*"):
        return "tif"
    if head[:2] != b"PK":
        return "desconhecido"
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
    except zipfile.BadZipFile:
        return "desconhecido"
    for kind, rx in _MARKERS:
        if any(rx.search(n) for n in names):
            return kind
    return "desconhecido"


# --- 3D Tiles ------------------------------------------------------------------------------------
def _pad8(b: bytes, fill: bytes = b" ") -> bytes:
    return b + fill * ((8 - len(b) % 8) % 8)


def make_b3dm(glb: bytes) -> bytes:
    ft = _pad8(json.dumps({"BATCH_LENGTH": 0}, separators=(",", ":")).encode())
    return b"b3dm" + struct.pack("<IIIIII", 1, 28 + len(ft) + len(glb), len(ft), 0, 0, 0) + ft + glb


def make_pnts(pos, rgb) -> bytes:
    n = len(pos)
    body = pos.astype("<f4").tobytes()
    ftj: dict[str, Any] = {"POINTS_LENGTH": n, "POSITION": {"byteOffset": 0}}
    if rgb is not None:
        ftj["RGB"] = {"byteOffset": len(body)}
        body += rgb.astype("u1")[:, :3].tobytes()
    body += b"\0" * ((8 - len(body) % 8) % 8)
    fj = _pad8(json.dumps(ftj, separators=(",", ":")).encode())
    return b"pnts" + struct.pack("<IIIIII", 1, 28 + len(fj) + len(body), len(fj), len(body), 0, 0) + fj + body


def enu_to_ecef(lon: float, lat: float, h: float) -> list[float]:
    """Matriz 4x4 (column-major, como pede o 3D Tiles) que leva o referencial local leste/norte/cima ao ECEF."""
    _, _, Transformer = _need_libs()
    x, y, z = Transformer.from_crs(4979, 4978, always_xy=True).transform(lon, lat, h)
    lo, la = math.radians(lon), math.radians(lat)
    e = [-math.sin(lo), math.cos(lo), 0.0]
    n = [-math.sin(la) * math.cos(lo), -math.sin(la) * math.sin(lo), math.cos(la)]
    u = [math.cos(la) * math.cos(lo), math.cos(la) * math.sin(lo), math.sin(la)]
    return [*e, 0.0, *n, 0.0, *u, 0.0, x, y, z, 1.0]


def _boxes(tf: list[float], lo, hi) -> tuple[list[float], list[float]]:
    """Caixa orientada local e a mesma no mundo (centro e semi-eixos transformados por tf)."""
    np, _, _ = _need_libs()
    c = [(float(a) + float(b)) / 2 for a, b in zip(lo, hi)]
    hv = [max((float(b) - float(a)) / 2, 1e-3) for a, b in zip(lo, hi)]
    local = [*c, hv[0], 0, 0, 0, hv[1], 0, 0, 0, hv[2]]
    m = np.array(tf).reshape(4, 4).T
    cw = m @ np.array([*c, 1.0])
    r = m[:3, :3]
    world = [*cw[:3].tolist(), *(r @ [hv[0], 0, 0]).tolist(), *(r @ [0, hv[1], 0]).tolist(), *(r @ [0, 0, hv[2]]).tolist()]
    return local, world


def _tile(box: list[float], ge: float, **extra: Any) -> dict:
    return {"boundingVolume": {"box": box}, "geometricError": ge, "refine": "REPLACE", **extra}


def _tileset(root: dict, ge: float) -> dict:
    return {"asset": {"gltfUpAxis": "Z", "version": "0.0"}, "geometricError": ge, "root": root}


# --- metadados -------------------------------------------------------------------------------------
def _read_metadata(xml: bytes) -> tuple[int, tuple[float, float, float]]:
    root = ElementTree.fromstring(xml)
    srs = (root.findtext("SRS") or "").strip()
    origin = (root.findtext("SRSOrigin") or "").strip()
    m = re.match(r"EPSG:(\d+)$", srs, re.I)
    if not m or origin.count(",") != 2:
        raise ConvertError(f"metadata.xml sem SRS/SRSOrigin utilizáveis (SRS={srs!r})")
    x, y, z = (float(v) for v in origin.split(","))
    return int(m.group(1)), (x, y, z)


def _geo_from_utm(epsg: int, origin: tuple[float, float, float]) -> tuple[float, float, float]:
    _, _, Transformer = _need_libs()
    try:
        return Transformer.from_crs(epsg, 4979, always_xy=True).transform(*origin)
    except Exception as exc:  # CRSError
        raise ConvertError(f"sistema de coordenadas EPSG:{epsg} não suportado: {exc}") from exc


def _find(root: Path, pattern: str) -> list[Path]:
    return sorted(p for p in root.rglob(pattern) if p.is_file())


# --- malha (obj, ply) ------------------------------------------------------------------------------
def _convert_mesh(kind: str, work: Path, out: zipfile.ZipFile) -> dict:
    np, trimesh, _ = _need_libs()
    dirname = "terra_obj" if kind == "obj" else "terra_ply"
    base = next((p for p in work.rglob(dirname) if p.is_dir()), None)
    if base is None or not (base / "metadata.xml").is_file():
        raise ConvertError(f"pacote {kind} sem {dirname}/metadata.xml: não dá para georreferenciar")
    epsg, origin = _read_metadata((base / "metadata.xml").read_bytes())
    lon, lat, h = _geo_from_utm(epsg, origin)
    tf = enu_to_ecef(lon, lat, h)
    files = [p for p in _find(base, f"*.{kind}")]
    if not files:
        raise ConvertError(f"nenhum arquivo .{kind} dentro de {dirname}/")
    blocks, lo_all, hi_all, nverts = [], None, None, 0
    for f in files:
        sc = trimesh.load(f, process=False)
        if isinstance(sc, trimesh.Trimesh):
            sc = trimesh.Scene(sc)
        if not sc.geometry:
            continue
        lo, hi = sc.bounds
        nverts += sum(len(g.vertices) for g in sc.geometry.values())
        name = re.sub(r"[^\w.-]", "_", f.stem) or "Block"
        while any(b == name for b, _ in blocks):
            name += "_"
        glb = trimesh.exchange.gltf.export_glb(sc)
        local, _w = _boxes(tf, lo, hi)
        inner = _tileset(_tile(local, GEOMETRIC_ERROR, content={"uri": f"{name}.b3dm"}, transform=tf), GEOMETRIC_ERROR * 40)
        out.writestr(f"terra_b3dms/{name}/tileset.json", json.dumps(inner, separators=(",", ":")))
        out.writestr(f"terra_b3dms/{name}/{name}.b3dm", make_b3dm(glb))
        blocks.append((name, (lo, hi)))
        lo_all = lo if lo_all is None else np.minimum(lo_all, lo)
        hi_all = hi if hi_all is None else np.maximum(hi_all, hi)
    if not blocks:
        raise ConvertError(f"os arquivos .{kind} não têm geometria")
    _l, world = _boxes(tf, lo_all, hi_all)
    top = _tileset(_tile(world, GEOMETRIC_ERROR * 55, children=[
        _tile(world, GEOMETRIC_ERROR * 40, content={"uri": f"{n}/tileset.json"}) for n, _ in blocks]), GEOMETRIC_ERROR * 55)
    out.writestr("terra_b3dms/tileset.json", json.dumps(top, separators=(",", ":")))
    return {"kind_out": "b3dm", "blocks": len(blocks), "vertices": nverts, "lon": lon, "lat": lat, "h": h,
            "descartado": ["AT/ (relatórios e aerotriangulação)", "metadata.xml", "LOD (tile único)"]}


# --- nuvem de pontos (normal_ply) --------------------------------------------------------------------
def _convert_points(work: Path, out: zipfile.ZipFile) -> dict:
    np, trimesh, _ = _need_libs()
    plys = _find(work, "cloud.ply") or [p for p in _find(work, "*.ply") if "terra_ply_with_normals" in p.as_posix()]
    geos = _find(work, "sfm_geo_desc.json")
    if not plys or not geos:
        raise ConvertError("normal_ply sem cloud.ply ou sem sfm_geo_desc.json (georreferenciamento)")
    geo = json.loads(geos[0].read_text(encoding="utf-8"))
    ref = geo.get("ref_GPS") or {}
    if geo.get("cs_type") != "LOCAL_ENU_CS" or not all(k in ref for k in ("longitude", "latitude", "altitude")):
        raise ConvertError(f"sfm_geo_desc.json em formato não suportado (cs_type={geo.get('cs_type')!r})")
    if any(abs(float(v)) > 1e-9 for v in geo.get("rvec") or [0, 0, 0]):
        raise ConvertError("sfm_geo_desc.json com rotação (rvec) diferente de zero: não suportado")
    pc = trimesh.load(plys[0], process=False)
    pos = np.asarray(pc.vertices, dtype="f8") * float(geo.get("scale") or 1.0) + np.asarray(geo.get("offset") or [0, 0, 0], dtype="f8")
    if not len(pos):
        raise ConvertError("nuvem de pontos vazia")
    col = None
    try:
        col = np.asarray(pc.colors)[:, :3] if len(getattr(pc, "colors", [])) else None
    except Exception:
        col = None
    lon, lat, h = float(ref["longitude"]), float(ref["latitude"]), float(ref["altitude"])
    tf = enu_to_ecef(lon, lat, h)
    lo, hi = pos.min(0), pos.max(0)
    ext = np.maximum(hi - lo, 1.0)
    cell = ext[:2] / 32.0   # ordena por célula (x, y) para os tiles não se sobreporem na nuvem inteira
    order = np.lexsort((np.floor((pos[:, 1] - lo[1]) / cell[1]), np.floor((pos[:, 0] - lo[0]) / cell[0])))
    pos, col = pos[order], (col[order] if col is not None else None)
    chunks = [(i, min(i + POINTS_PER_TILE, len(pos))) for i in range(0, len(pos), POINTS_PER_TILE)]
    local, world = _boxes(tf, lo, hi)
    if len(chunks) == 1:
        root = _tile(local, GEOMETRIC_ERROR, content={"uri": "cloud.pnts"}, transform=tf)
        out.writestr("terra_pnts/BlockR/cloud.pnts", make_pnts(pos, col))
    else:
        kids = []
        for k, (a, b) in enumerate(chunks):
            out.writestr(f"terra_pnts/BlockR/cloud_{k}.pnts", make_pnts(pos[a:b], col[a:b] if col is not None else None))
            cl, _w = _boxes(tf, pos[a:b].min(0), pos[a:b].max(0))
            kids.append(_tile(cl, GEOMETRIC_ERROR, content={"uri": f"cloud_{k}.pnts"}))
        root = _tile(local, GEOMETRIC_ERROR * 40, transform=tf, children=kids)
        root["refine"] = "ADD"
    out.writestr("terra_pnts/BlockR/tileset.json", json.dumps(_tileset(root, GEOMETRIC_ERROR * 40), separators=(",", ":")))
    top = _tileset(_tile(world, GEOMETRIC_ERROR * 55, children=[
        _tile(world, GEOMETRIC_ERROR * 40, content={"uri": "BlockR/tileset.json"})]), GEOMETRIC_ERROR * 55)
    out.writestr("terra_pnts/tileset.json", json.dumps(top, separators=(",", ":")))
    return {"kind_out": "pnts", "points": int(len(pos)), "tiles": len(chunks), "colors": col is not None,
            "lon": lon, "lat": lat, "h": h,
            "descartado": ["normais dos pontos", "AT/ e relatórios", "sfm_geo_desc.json"]}


# --- API -------------------------------------------------------------------------------------------
def convert(src: Path, dst: Path, *, max_mib: int = DEFAULT_MAX_MIB) -> dict:
    """Converte o zip `src` (obj, ply ou normal_ply) em um zip 3D Tiles em `dst`. Devolve o resumo da conversão."""
    kind = classify(src)
    if kind == "osgb":
        raise ConvertError("osgb sem conversor: as texturas ficam embutidas no formato OSG")
    if kind not in KINDS_CONVERTIBLE:
        raise ConvertError(f"formato {kind!r} não é convertível")
    size = src.stat().st_size
    if size > max_mib * 1024 * 1024:
        raise ConvertError(f"pacote de {size / 2 ** 20:.0f} MiB acima do limite de {max_mib} MiB "
                           "(a conversão carrega o modelo em memória); aumente --max-mib se houver RAM")
    _need_libs()
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = dst.with_name(dst.name + ".part")
    try:
        with tempfile.TemporaryDirectory(prefix="fh2conv-", dir=dst.parent) as td:
            work = Path(td)
            with zipfile.ZipFile(src) as z:
                for i in z.infolist():  # extração segura: nada fora do diretório de trabalho
                    target = (work / i.filename).resolve()
                    if work.resolve() not in target.parents and target != work.resolve():
                        raise ConvertError(f"entrada de zip fora do diretório: {i.filename!r}")
                z.extractall(work)
            with zipfile.ZipFile(tmp_out, "w", zipfile.ZIP_DEFLATED) as out:
                info = _convert_points(work, out) if kind == "normal_ply" else _convert_mesh(kind, work, out)
        with zipfile.ZipFile(tmp_out) as chk:  # confere antes de entregar
            bad = chk.testzip()
            tops = [n for n in chk.namelist() if re.fullmatch(r"terra_(b3dms|pnts)/tileset\.json", n)]
            if bad or len(tops) != 1:
                raise ConvertError("pacote gerado inválido")
            json.loads(chk.read(tops[0]))
        shutil.move(str(tmp_out), dst)
    finally:
        tmp_out.unlink(missing_ok=True)
    info.update(kind_in=kind, bytes_in=size, bytes_out=dst.stat().st_size)
    return info


def prepare(local: Path, workdir: Path, *, max_mib: int = DEFAULT_MAX_MIB) -> tuple[Path, dict | None]:
    """Devolve (arquivo a enviar, resumo). Se o modelo já serve ao OP, devolve o próprio arquivo e None.
    Reaproveita o convertido anterior se ele for mais novo que o original."""
    kind = classify(local)
    if kind not in KINDS_CONVERTIBLE and kind != "osgb":
        return local, None
    dst = workdir / f"{local.stem}.3dtiles.zip"
    if dst.is_file() and dst.stat().st_mtime >= local.stat().st_mtime and kind != "osgb":
        return dst, {"kind_in": kind, "reaproveitado": True, "bytes_in": local.stat().st_size, "bytes_out": dst.stat().st_size}
    return dst, convert(local, dst, max_mib=max_mib)
