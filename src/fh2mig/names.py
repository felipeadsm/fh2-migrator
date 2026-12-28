import unicodedata


def norm(v: str) -> str:
    """Compara nomes sem diferenciar caixa nem acento ('ÁREA TESTE' == 'Area Teste')."""
    return "".join(c for c in unicodedata.normalize("NFKD", v or "") if not unicodedata.combining(c)).casefold().strip()


def sibling_names(state, project: str) -> dict[str, str]:
    """Nome de cada pasta de mídia no OP. O OP resolve pasta por NOME (callback de upload usa `path`), então irmãs
    homônimas seriam fundidas: a 2ª, 3ª... recebem ' (2)', ' (3)'. Ordem pelo id de origem, estável entre execuções."""
    rows = state.query("SELECT source_id, COALESCE(parent_id,'') p, name FROM items WHERE kind='media_folder' AND project=? "
                       "ORDER BY CAST(source_id AS INTEGER), source_id", (project,))
    seen: dict[tuple[str, str], int] = {}
    out: dict[str, str] = {}
    for r in rows:
        base = r["name"] or r["source_id"]
        n = seen[(r["p"], base)] = seen.get((r["p"], base), 0) + 1
        out[r["source_id"]] = base if n == 1 else f"{base} ({n})"
    return out
