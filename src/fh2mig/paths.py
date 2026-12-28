"""Caminhos locais seguros: nomes sanitizados, árvore de pastas e proteção contra path traversal."""
from __future__ import annotations

import re
from pathlib import Path

_BAD = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def safe_name(name: str, fallback: str = "sem-nome", limit: int = 120) -> str:
    s = _BAD.sub("_", (name or "").strip()).strip(" .")
    if not s or s in {".", ".."}:
        s = fallback
    if s.split(".")[0].lower() in _RESERVED:
        s = f"_{s}"
    return s[:limit].rstrip(" .") or fallback


def safe_join(root: Path, *parts: str) -> Path:
    """Junta partes garantindo que o resultado permaneça dentro de root."""
    root_r = root.resolve()
    target = root_r.joinpath(*parts).resolve()
    if root_r != target and root_r not in target.parents:
        raise ValueError(f"caminho fora da raiz: {parts!r}")
    return target


def build_folder_paths(folders: dict[str, tuple[str, str | None]]) -> dict[str, str]:
    """folders: id -> (nome, id_pai|None). Devolve id -> caminho relativo ('a/b/c').

    Irmãos com o mesmo nome sanitizado ganham sufixo '~id' para não colidir.
    Ciclos e pais desconhecidos tratam o nó como raiz.
    """
    children: dict[str | None, list[str]] = {}
    for fid, (_, pid) in folders.items():
        children.setdefault(pid if pid in folders else None, []).append(fid)

    out: dict[str, str] = {}
    stack: list[tuple[str, str]] = [(fid, "") for fid in sorted(children.get(None, []))]
    seen: set[str] = set()
    while stack:
        fid, base = stack.pop()
        if fid in seen:
            continue
        seen.add(fid)
        name = safe_name(folders[fid][0], fallback=f"pasta-{fid}")
        out[fid] = f"{base}/{name}" if base else name
        for kid in sorted(children.get(fid, [])):
            stack.append((kid, out[fid]))

    # desambigua irmãos homônimos
    by_path: dict[str, list[str]] = {}
    for fid, p in out.items():
        by_path.setdefault(p, []).append(fid)
    for p, ids in by_path.items():
        if len(ids) > 1:
            for fid in ids:
                out[fid] = f"{p}~{fid}"
    # sufixos precisam propagar para descendentes
    final: dict[str, str] = {}

    def resolve(fid: str, depth: int = 0) -> str:
        if fid in final:
            return final[fid]
        name = out[fid].rsplit("/", 1)[-1]
        pid = folders[fid][1]
        if pid in folders and pid != fid and depth < 256:
            final[fid] = f"{resolve(pid, depth + 1)}/{name}"
        else:
            final[fid] = name
        return final[fid]

    for fid in out:
        resolve(fid)
    return final


def file_name(name: str, suffix: str, fallback: str) -> str:
    base = safe_name(name, fallback=fallback)
    if suffix and not base.lower().endswith(suffix.lower()):
        base += suffix
    return base


def sniff_ext(path: Path) -> str | None:
    """Extensão pelo conteúdo. Os modelos 2D da Cloud são TIFF, mas o nome local sai '.zip'; o OP decide o tipo pela
    extensão do objeto e um TIFF chamado .zip falha ao descompactar (code 221018)."""
    try:
        with path.open("rb") as f:
            head = f.read(4)
    except OSError:
        return None
    if head in (b"II*\x00", b"MM\x00*"):
        return ".tif"
    if head[:2] == b"PK":
        return ".zip"
    return None


def store_path(root: Path, dest: Path) -> str:
    """Caminho gravado no estado: relativo à pasta de downloads (o estado continua válido em outra máquina/volume)."""
    try:
        return dest.relative_to(root).as_posix()
    except ValueError:
        return str(dest)


def resolve_path(root: Path, stored: str | None) -> Path:
    p = Path(stored or "")
    return p if p.is_absolute() else root / p
