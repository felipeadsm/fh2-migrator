"""Contador de progresso com taxa móvel e ETA ao vivo."""
from __future__ import annotations

import time
from collections import deque


class Meter:
    def __init__(self, total_files: int = 0, total_bytes: int = 0, window_s: float = 30.0):
        self.total_files, self.total_bytes = total_files, total_bytes
        self.files = self.bytes = self.failed = 0
        self._win = window_s
        self._ev: deque[tuple[float, int]] = deque()
        self.t0 = time.monotonic()

    def add_bytes(self, n: int) -> None:
        now = time.monotonic()
        self.bytes += n
        self._ev.append((now, n))
        while self._ev and now - self._ev[0][0] > self._win:
            self._ev.popleft()

    def file_done(self, ok: bool = True) -> None:
        if ok:
            self.files += 1
        else:
            self.failed += 1

    @property
    def rate(self) -> float:
        if not self._ev:
            return 0.0
        span = max(time.monotonic() - self._ev[0][0], 1.0)
        return sum(n for _, n in self._ev) / span

    @property
    def eta(self) -> float | None:
        left = self.total_bytes - self.bytes
        r = self.rate
        if left <= 0:
            return 0.0
        return left / r if r > 0 else None

    def line(self) -> str:
        from .human import human_bytes, human_duration

        return (f"{self.files:,}/{self.total_files:,} arq  {human_bytes(self.bytes)}/{human_bytes(self.total_bytes)}  "
                f"{human_bytes(self.rate)}/s  falhas {self.failed}  ETA {human_duration(self.eta)}")
