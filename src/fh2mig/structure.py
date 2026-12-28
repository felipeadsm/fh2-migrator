"""Separa, na árvore de pastas da mídia, a estrutura que alguém desenhou (01.TORRES/01.SETOR/AREA-7...) do que a Cloud
gera sozinha (uma pasta por missão com data e hora, uma por voo, AutoRecord, M3TD...).

Critério: a pasta entra se tem no máximo `max_depth` níveis e nenhum segmento do caminho casa com os padrões
automáticos. Um segmento automático tira a pasta e tudo que está abaixo dela.
"""
from __future__ import annotations

import re

# 'Record' é a pasta de gravações ao vivo que o OP já traz; as demais são geradas pela DJI/Cloud a cada missão ou voo.
AUTO = re.compile(r"FLY-TO|^AutoRecord$|^Ai_Alert_Record$|^Remote-Control$|^DJI_\d|^ZipRecord|^annotate$|\(UTC-?\d+\)"
                  r"|^M3TD|^Livestream|^Record$", re.I)


def is_structure(rel_path: str | None, max_depth: int = 3, skip: tuple[re.Pattern, ...] = ()) -> bool:
    parts = [p for p in (rel_path or "").split("/") if p]
    if not parts or len(parts) > max_depth:
        return False
    return not any(AUTO.search(p) or any(x.search(p) for x in skip) for p in parts)
