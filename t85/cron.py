"""Espressioni cron a 5 campi (minuto ora giorno mese giorno-settimana), senza dipendenze esterne.

Supporta *, */n, a-b, a-b/n e liste separate da virgole. Giorno della settimana: 0-6, 0 = domenica.
"""
from __future__ import annotations

from datetime import datetime, timedelta

_RANGES = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 6)]


def _field(expr: str, lo: int, hi: int) -> set[int]:
    values: set[int] = set()
    for part in expr.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            step = int(s)
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            a, b = (int(x) for x in part.split("-", 1))
        else:
            a = b = int(part)
        if a < lo or b > hi or a > b or step < 1:
            raise ValueError(f"campo cron non valido: {expr}")
        values.update(range(a, b + 1, step))
    return values


class Cron:
    def __init__(self, expr: str):
        parts = expr.split()
        if len(parts) != 5:
            raise ValueError(f"cron a 5 campi richiesto: {expr}")
        self.expr = expr
        self.minute, self.hour, self.day, self.month, self.dow = (
            _field(p, lo, hi) for p, (lo, hi) in zip(parts, _RANGES))
        self._day_any = parts[2] == "*"
        self._dow_any = parts[4] == "*"

    def matches(self, t: datetime) -> bool:
        dow = (t.weekday() + 1) % 7
        if self._day_any or self._dow_any:
            day_ok = t.day in self.day and dow in self.dow
        else:  # semantica cron standard: basta uno dei due
            day_ok = t.day in self.day or dow in self.dow
        return t.minute in self.minute and t.hour in self.hour and t.month in self.month and day_ok

    def next_after(self, t: datetime) -> datetime:
        """Primo istante (al minuto) strettamente successivo a t."""
        cand = t.replace(second=0, microsecond=0) + timedelta(minutes=1)
        for _ in range(366 * 24 * 60):
            if cand.month not in self.month:
                cand = (cand.replace(day=1, hour=0, minute=0) + timedelta(days=32)).replace(day=1)
                continue
            if self.matches(cand):
                return cand
            if cand.hour not in self.hour:
                cand = cand.replace(minute=0) + timedelta(hours=1)
                continue
            cand += timedelta(minutes=1)
        raise ValueError(f"nessuna esecuzione entro un anno: {self.expr}")
