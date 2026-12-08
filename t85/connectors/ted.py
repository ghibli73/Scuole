"""A2 – TED Search API v3 (https://docs.ted.europa.eu/api/latest/search.html).

POST https://api.ted.europa.eu/v3/notices/search, nessuna autenticazione.
Corpo: query (sintassi esperta), fields, limit (max 250), page o paginationMode=ITERATION.
Il formato dei campi multilingue va confermato con una prova dal server (non raggiungibile
dall'ambiente di sviluppo): il parser accetta stringhe, liste e oggetti per lingua.
"""
from __future__ import annotations

import re

from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from t85.connectors.common import PILOT_REGIONS, cpv_code_for, load_yaml, now_iso, raw_hash
from t85.http import PoliteClient
from t85.normalize import clean_spaces, parse_iso

ENDPOINT = "https://api.ted.europa.eu/v3/notices/search"
NUTS_REGION = {"ITH4": "FVG", "ITH3": "VEN", "ITC4": "LOM"}
FIELDS = [
    "publication-number", "notice-title", "buyer-name", "buyer-country", "place-of-performance",
    "classification-cpv", "deadline-receipt-tender-date-lot", "notice-type", "publication-date",
    "total-value", "links",
]


class SchemaChanged(Exception):
    pass


def build_query(since: datetime, cpv_codes: list[str], nuts: list[str]) -> str:
    cpv = " ".join(cpv_codes)
    places = " ".join(nuts)
    return (f"classification-cpv IN ({cpv}) AND place-of-performance IN ({places}) "
            f"AND publication-date>={since.strftime('%Y%m%d')} SORT BY publication-date DESC")


def _first_text(value: Any, prefer=("ita", "ITA", "it", "eng", "ENG")) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        for v in value:
            t = _first_text(v, prefer)
            if t:
                return t
        return None
    if isinstance(value, dict):
        for k in prefer:
            if k in value:
                return _first_text(value[k], prefer)
        for v in value.values():
            t = _first_text(v, prefer)
            if t:
                return t
    return str(value)


def _as_list(value: Any) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _date_iso(value: Any) -> str | None:
    text = _first_text(value)
    if not text:
        return None
    # eForms: data senza ora ma con fuso ("2027-01-25+01:00"). fromisoformat la leggerebbe come ore 01:00:
    # si usa l'inizio del giorno nel fuso indicato (scelta prudente: non fa perdere la scadenza).
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(Z|[+-]\d{2}:\d{2})?", text.strip())
    if m:
        tz = m.group(2) or "+00:00"
        text = f"{m.group(1)}T00:00:00{'+00:00' if tz == 'Z' else tz}"
    try:
        d = parse_iso(text)
    except ValueError:
        return None
    if d and d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.isoformat() if d else None


def notice_kind(value: Any) -> str | None:
    """Tipo di avviso eForms -> tipo interno. None = da ignorare (preinformazione: non si partecipa).
    cn-* bando; can-*, veat = gia aggiudicato; corr = rettifica."""
    nt = (_first_text(value) or "").lower()
    if not nt or nt.startswith(("cn-", "subco")):
        return "bando"
    if nt.startswith("can-") or nt == "veat":
        return "esito"
    if nt.startswith("corr"):
        return "rettifica"
    if nt.startswith("pin-"):
        return None
    return "altro"


def parse_notice(n: dict) -> dict | None:
    pn = n.get("publication-number")
    if not pn:
        raise SchemaChanged("publication-number mancante")
    kind = notice_kind(n.get("notice-type"))
    if kind is None:
        return None
    places = [str(p) for p in _as_list(n.get("place-of-performance"))]
    region = next((NUTS_REGION[p[:4]] for p in places if p[:4] in NUTS_REGION), None)
    deadlines = [datetime.fromisoformat(d) for d in (_date_iso(x) for x in _as_list(n.get("deadline-receipt-tender-date-lot"))) if d]
    cpvs = sorted({c for c in (cpv_code_for(str(x)) for x in _as_list(n.get("classification-cpv"))) if c})
    title = clean_spaces(_first_text(n.get("notice-title"))) or f"Avviso TED {pn}"
    buyer = clean_spaces(_first_text(n.get("buyer-name"))) or "(acquirente non indicato)"
    links = n.get("links") or {}
    html = _first_text((links.get("html") or {}), prefer=("ITA", "ita", "ENG", "eng")) if isinstance(links, dict) else None
    url = html or f"https://ted.europa.eu/it/notice/{pn}/pdf"  # formato visto su ted.europa.eu
    value = n.get("total-value")
    try:
        value = float(_first_text(value)) if value is not None else None
    except (TypeError, ValueError):
        value = None
    deadline = min(deadlines) if deadlines else None
    return {
        "source_code": "ted",
        "external_id": pn,
        "source_url": url,
        "fetched_at": now_iso(),
        "raw_sha256": raw_hash(n),
        "title": title,
        "notice_type": kind,
        "authority": {"name": buyer},
        "published_at": _date_iso(n.get("publication-date")),
        "deadline_at": deadline.isoformat() if deadline else None,
        "deadline_structured": deadline is not None,
        "participation": "piattaforma_telematica",
        "estimated_value": value,
        "cpv_codes": cpvs,
        "region": region,
        "execution_place": ", ".join(places) or None,
        "identifiers": [],
    }


def fetch(client: PoliteClient, *, now: datetime | None = None, lookback_days: int = 7,
          limit: int = 250, max_pages: int = 40) -> Iterator[dict]:
    now = now or datetime.now(timezone.utc)
    cpv_cfg = load_yaml("search/cpv.yaml")
    codes = [e["code"] for e in cpv_cfg["primary"] + cpv_cfg["secondary"]]
    payload: dict[str, Any] = {
        "query": build_query(now - timedelta(days=lookback_days), codes, list(NUTS_REGION)),
        "fields": FIELDS, "limit": limit, "paginationMode": "ITERATION",
    }
    for _ in range(max_pages):
        data = client.post_json(ENDPOINT, payload).json()
        if "notices" not in data:
            raise SchemaChanged("risposta senza 'notices'")
        for n in data["notices"]:
            cand = parse_notice(n)
            if cand and cand["region"] in PILOT_REGIONS:
                yield cand
        token = data.get("iterationNextToken")
        if not token or not data["notices"]:
            break
        payload["iterationNextToken"] = token
