"""Normalizzazione deterministica di testi, territori e identificativi."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime

# Province delle regioni pilota: nome normalizzato -> (sigla, regione)
PROVINCES: dict[str, tuple[str, str]] = {
    # Friuli Venezia Giulia
    "udine": ("UD", "FVG"), "pordenone": ("PN", "FVG"), "gorizia": ("GO", "FVG"), "trieste": ("TS", "FVG"),
    # Veneto
    "venezia": ("VE", "VEN"), "verona": ("VR", "VEN"), "vicenza": ("VI", "VEN"), "padova": ("PD", "VEN"),
    "treviso": ("TV", "VEN"), "rovigo": ("RO", "VEN"), "belluno": ("BL", "VEN"),
    # Lombardia
    "milano": ("MI", "LOM"), "bergamo": ("BG", "LOM"), "brescia": ("BS", "LOM"), "como": ("CO", "LOM"),
    "cremona": ("CR", "LOM"), "lecco": ("LC", "LOM"), "lodi": ("LO", "LOM"), "mantova": ("MN", "LOM"),
    "monza e della brianza": ("MB", "LOM"), "monza e brianza": ("MB", "LOM"), "pavia": ("PV", "LOM"),
    "sondrio": ("SO", "LOM"), "varese": ("VA", "LOM"),
}
SIGLA_TO_REGION = {sigla: region for sigla, region in PROVINCES.values()}
REGION_NAMES = {"friuli venezia giulia": "FVG", "friuli-venezia giulia": "FVG", "veneto": "VEN", "lombardia": "LOM"}

CIG_RE = re.compile(r"\b(?:CIG[:\s.]*)?([0-9A-Z]{10})\b")
CIG_STRICT_RE = re.compile(r"\bCIG[\s.:n°]*([0-9A-Z]{10})\b", re.IGNORECASE)


def strip_accents(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def norm_text(text: str | None) -> str:
    """Minuscole, senza accenti, apostrofi uniformi, spazi compressi."""
    if not text:
        return ""
    t = strip_accents(text).lower().replace("’", "'").replace("`", "'")
    t = re.sub(r"[^a-z0-9' ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def clean_spaces(text: str | None) -> str | None:
    if text is None:
        return None
    return re.sub(r"\s+", " ", text).strip() or None


def province_from_name(name: str | None) -> tuple[str | None, str | None]:
    """Restituisce (sigla, regione) da un nome di provincia o da una sigla."""
    if not name:
        return None, None
    key = norm_text(name)
    if key.upper() in SIGLA_TO_REGION and len(key) == 2:
        return key.upper(), SIGLA_TO_REGION[key.upper()]
    if key in PROVINCES:
        return PROVINCES[key]
    return None, None


def region_from_name(name: str | None) -> str | None:
    return REGION_NAMES.get(norm_text(name).replace(" - ", " ")) if name else None


def extract_cigs(text: str | None) -> list[str]:
    """CIG esplicitamente preceduti dalla sigla CIG (evita falsi positivi)."""
    if not text:
        return []
    seen: list[str] = []
    for m in CIG_STRICT_RE.finditer(text):
        cig = m.group(1).upper()
        if cig not in seen:
            seen.append(cig)
    return seen


def fingerprint(authority_key: str, title: str, deadline: datetime | None) -> str:
    """Impronta per la deduplica: ente + oggetto normalizzato + giorno di scadenza."""
    day = deadline.date().isoformat() if deadline else "-"
    raw = f"{norm_text(authority_key)}|{norm_text(title)[:300]}|{day}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    v = value.strip().replace("Z", "+00:00")
    return datetime.fromisoformat(v)


_IT_DATE = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\b")


def parse_it_date(text: str | None) -> datetime | None:
    """Data italiana gg/mm/aaaa (senza ora)."""
    if not text:
        return None
    m = _IT_DATE.search(text)
    if not m:
        return None
    d, mth, y = (int(x) for x in m.groups())
    try:
        return datetime(y, mth, d)
    except ValueError:
        return None
