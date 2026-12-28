"""Regras de exclusão: pastas (ou padrões) da mídia que não devem ser baixadas nem enviadas.

Uma regra é um caminho relativo à raiz da biblioteca de mídia, como aparece na coluna `caminho` dos CSVs
(`ZipRecord/LOTE-01`). Vale para a pasta e tudo que está dentro dela. Aceita `*` e `?` (por segmento).
A comparação ignora maiúsculas e minúsculas. Os itens excluídos ficam com situação `excluded` no estado, nunca
são apagados, e voltam à fila se a regra deixar de existir.
"""
from __future__ import annotations

from fnmatch import fnmatchcase
from typing import Iterable

from .state import State

EXCLUDABLE_KINDS = ("media_file", "media_folder")
_OPEN = ("pending", "failed")


def normalize(rule: str) -> str:
    return "/".join(p for p in rule.replace("\\", "/").strip().strip("/").casefold().split("/") if p)


def parse(raw: Iterable[str]) -> tuple[str, ...]:
    out: list[str] = []
    for r in raw:
        n = normalize(r)
        if n and n not in out:
            out.append(n)
    return tuple(out)


def matches(rel_path: str | None, rules: tuple[str, ...]) -> bool:
    """True se o caminho é a pasta da regra ou está dentro dela."""
    if not rel_path or not rules:
        return False
    parts = normalize(rel_path).split("/")
    for rule in rules:
        n = rule.count("/") + 1
        if n <= len(parts) and fnmatchcase("/".join(parts[:n]), rule):
            return True
    return False


def apply(state: State, rules: tuple[str, ...]) -> dict[str, int]:
    """Sincroniza o estado com as regras atuais. Declarativo: o que não casa mais volta para a fila.

    Só mexe em itens ainda não concluídos (pending/failed); o que já foi baixado ou enviado fica como está.
    Devolve contagens dos itens atualmente excluídos.
    """
    rows = state.query(
        f"SELECT key, rel_path, dl_status, up_status FROM items WHERE kind IN ({','.join('?' * len(EXCLUDABLE_KINDS))})",
        EXCLUDABLE_KINDS)
    to_exclude: list[tuple[str]] = []
    to_release: list[tuple[str]] = []
    for r in rows:
        hit = matches(r["rel_path"], rules)
        if hit and (r["dl_status"] in _OPEN or r["up_status"] in _OPEN):
            to_exclude.append((r["key"],))
        elif not hit and "excluded" in (r["dl_status"], r["up_status"]):
            to_release.append((r["key"],))
    with state._lock:
        state._db.execute("BEGIN")
        state._db.executemany(
            "UPDATE items SET dl_status=CASE WHEN dl_status IN ('pending','failed') THEN 'excluded' ELSE dl_status END,"
            " up_status=CASE WHEN up_status IN ('pending','failed') THEN 'excluded' ELSE up_status END WHERE key=?",
            to_exclude)
        state._db.executemany(
            "UPDATE items SET dl_status=CASE WHEN dl_status='excluded' THEN 'pending' ELSE dl_status END,"
            " up_status=CASE WHEN up_status='excluded' THEN 'pending' ELSE up_status END WHERE key=?",
            to_release)
        state._db.execute("COMMIT")
    cur = state.query(
        "SELECT COUNT(*) n, COALESCE(SUM(CASE WHEN kind='media_file' THEN size END),0) b, "
        "COALESCE(SUM(kind='media_file'),0) f FROM items WHERE dl_status='excluded' OR up_status='excluded'")[0]
    return {"items": int(cur["n"]), "files": int(cur["f"]), "bytes": int(cur["b"]),
            "newly": len(to_exclude), "released": len(to_release)}
