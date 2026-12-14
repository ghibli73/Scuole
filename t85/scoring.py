"""Punteggio commerciale deterministico 0-100 (config/scoring.yaml, sez. 8).

Le regole del file YAML sono descrittive: qui ciascuna e implementata in modo esplicito,
cosi lo stesso input produce sempre lo stesso punteggio e ogni punto ha una motivazione.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from functools import lru_cache

from t85.connectors.common import load_yaml
from t85.normalize import norm_text

PILOT = {"FVG", "VEN", "LOM"}


@lru_cache
def config() -> dict:
    return load_yaml("scoring.yaml")


def _easter(year: int) -> date:
    a, b, c = year % 19, year // 100, year % 100
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month, day = divmod(h + l_ - 7 * m + 114, 31)
    return date(year, month, day + 1)


def italian_holidays(year: int) -> set[date]:
    fixed = [(1, 1), (1, 6), (4, 25), (5, 1), (6, 2), (8, 15), (11, 1), (12, 8), (12, 25), (12, 26)]
    days = {date(year, mth, d) for mth, d in fixed}
    days.add(_easter(year) + timedelta(days=1))  # Lunedi dell'Angelo
    return days


def working_days_between(start: datetime, end: datetime) -> int:
    """Giorni lavorativi interi (lun-ven, festivi nazionali esclusi) dopo start fino a end compreso."""
    if end <= start:
        return 0
    d, last = start.date(), end.date()
    hol: dict[int, set[date]] = {}
    n = 0
    while d < last:
        d += timedelta(days=1)
        if d.weekday() < 5 and d not in hol.setdefault(d.year, italian_holidays(d.year)):
            n += 1
    return n


def _value(v) -> tuple[int, str]:
    c = config()["components"]["value"]
    if v is None:
        return c["unknown"], "valore non indicato"
    v = float(v)
    for band in c["bands"]:
        if v >= band["min"]:
            return band["points"], f"valore {v:,.0f} EUR (fascia da {band['min']:,})".replace(",", ".")
    return 0, "valore nullo"


def _time(deadline: datetime | None, now: datetime) -> tuple[int, str]:
    c = config()["components"]["time"]
    if deadline is None:
        return 0, "scadenza non nota"
    days = working_days_between(now, deadline)
    if deadline <= now:
        return 0, "scaduta"
    for band in c["bands"]:
        if days >= band["min_days"]:
            return band["points"], f"{days} giorni lavorativi alla scadenza"
    return 0, f"{days} giorni lavorativi"


def _fit(t: dict, consip_aq: bool, destinations: list[str]) -> tuple[int, list[str]]:
    c = config()["components"]["t85_fit"]
    pts, why = 0, []
    if consip_aq:
        # utente 2026-12-14: anche le gare grandi Consip hanno un punteggio (prima valevano 0)
        why.append("accordo quadro Consip: Turismo 85 non e nell'AQ, verificare come partecipare")
    part = t.get("participation") or "non_indicata"
    if part == "mepa":
        pts += 8
        why.append("partecipazione su MePA (T85 abilitata): +8")
    elif part in ("pec", "email", "piattaforma_telematica"):
        pts += 6
        why.append(f"partecipazione via {part}: +6")
    nt = t.get("notice_type")
    if nt in ("indagine_mercato", "manifestazione_interesse", "richiesta_preventivi"):
        pts += 6
        why.append(f"{nt.replace('_', ' ')} (procedura sotto soglia): +6")
    elif nt == "bando":
        pts += 4
        why.append("bando: +4")
    lang = {norm_text(d) for d in c.get("t85_language_destinations") or []}
    other = {norm_text(d) for d in c.get("t85_destinations") or []}
    hit_lang = [d for d in destinations if norm_text(d) in lang]
    hit_other = [d for d in destinations if norm_text(d) in other]
    if hit_lang:
        pts += 8
        why.append(f"mete dei soggiorni linguistici ({', '.join(hit_lang)}): +8")
    elif hit_other:
        pts += 4
        why.append(f"mete tipiche dei viaggi di istruzione ({', '.join(hit_other)}): +4")
    return min(pts, c["max"]), why


def _completeness(t: dict, has_documents: bool, has_cig: bool) -> tuple[int, list[str]]:
    c = config()["components"]["completeness"]
    present = {
        "deadline_at": t.get("deadline_at") is not None and bool(t.get("deadline_verified")),
        "participation": (t.get("participation") or "non_indicata") != "non_indicata",
        "estimated_value": t.get("estimated_value") is not None,
        "documents": has_documents,
        "cig": has_cig,
    }
    have = [f for f in c["fields"] if present.get(f)]
    return min(len(have) * c["points_each"], c["max"]), have


def _proximity(t: dict) -> tuple[int, str]:
    c = config()["components"]["proximity"]
    prov = (t.get("province") or "").upper()
    if prov in c["province_points"]:
        pts = min(c["province_points"][prov], c["max"])
        return pts, (f"stessa provincia della sede ({prov})" if prov == c["home_province"]
                     else f"provincia {prov}, vicina alla sede di {c['home_province']}")
    if t.get("region") == c["home_region"]:
        return c["province_points"].get("PN", 4), f"regione della sede ({c['home_region']})"
    if t.get("region") in PILOT:
        return c["pilot_region_points"], "regione pilota lontana dalla sede"
    return 0, "fuori dalle regioni pilota"


def _relevance(category: str, is_relevant: bool) -> int:
    if not is_relevant:
        return 0
    c = config()["components"]["relevance"]
    return min(int(c["points"].get(category, 0)), c["max"])


def score(t: dict, *, category: str, is_relevant: bool, consip_aq: bool = False,
          destinations: list[str] | None = None, has_documents: bool = False, has_cig: bool = False,
          now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    rel = _relevance(category, is_relevant)
    if not is_relevant:
        # una procedura non pertinente non ha valore commerciale: punteggio 0 su tutto
        return {"relevance": 0, "value": 0, "t85_fit": 0, "time": 0, "completeness": 0, "proximity": 0,
                "explanation": {"version": config()["version"], "nota": "non pertinente"}}
    val, val_why = _value(t.get("estimated_value"))
    tim, tim_why = _time(t.get("deadline_at"), now)
    fit, fit_why = _fit(t, consip_aq, destinations or [])
    comp, comp_have = _completeness(t, has_documents, has_cig)
    prox, prox_why = _proximity(t)
    return {
        "relevance": rel, "value": val, "t85_fit": fit, "time": tim, "completeness": comp, "proximity": prox,
        "explanation": {
            "version": config()["version"],
            "relevance": f"categoria {category}",
            "value": val_why, "time": tim_why, "t85_fit": fit_why,
            "completeness": comp_have, "proximity": prox_why,
        },
    }


def total(s: dict) -> int:
    return sum(s[k] for k in ("relevance", "value", "t85_fit", "time", "completeness", "proximity"))
