"""Listagem dos filhos diretos de UMA pasta, tolerante à paginação instável do servidor."""
from __future__ import annotations

from typing import Any

from .http import FH2Http


def as_list(data: Any) -> list[dict]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict) and isinstance(data.get("list"), list):
        return [x for x in data["list"] if isinstance(x, dict)]
    return []


async def children(http: FH2Http, url: str, project: str, parent_id: str | int,
                   sizes: tuple[int, ...] = (100, 37, 71, 53, 29, 13),
                   size_key: str = "page_size") -> tuple[list[dict], int, bool]:
    """Filhos diretos de UMA pasta (0 = raiz). A paginação do servidor repete e pula itens (ordem instável),
    então a pasta só vale quando os ids ÚNICOS atingem o total que ele declara; senão repete com outro tamanho
    de página e une os resultados. Retorna (itens, total declarado, completo)."""
    seen: dict[str, dict] = {}
    total = 0
    for size in sizes:
        page = 1
        while True:
            d = await http.get(url, project=project, params={"page": page, size_key: size, "parent_id": parent_id}) or {}
            rows = as_list(d)
            pag = d.get("pagination") or {}
            total = int(pag.get("total") or 0)
            eff = int(pag.get("page_size") or 0) or len(rows) or size  # o servidor pode limitar o tamanho da página
            for r in rows:
                if r.get("id") is not None:
                    seen[str(r["id"])] = r
            if not rows or page * eff >= total:
                break
            page += 1
        if len(seen) >= total:
            break
    return list(seen.values()), total, len(seen) >= total
