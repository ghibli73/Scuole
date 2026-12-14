"""A7 Classifier Matcher: pertinenza e categoria con regole deterministiche (config/search).

Stessi dati in ingresso = stessa classificazione. Nessun modello linguistico: i casi incerti
(solo CPV, senza parole chiave) restano con confidenza bassa e il motivo "da verificare".
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache

from t85.connectors.common import load_yaml
from t85.matching import match
from t85.normalize import norm_text

RULESET_VERSION = "2026.12-j"

# Ordine di preferenza quando il testo contiene piu categorie (priorita del committente: prima i soggiorni
# linguistici, poi Erasmus e mobilita, poi i viaggi di istruzione; i servizi per ultimi).
CATEGORY_PRIORITY = ["stage_linguistico", "soggiorno_studio", "mobilita_erasmus", "pcto_estero",
                     "viaggio_istruzione", "campo_scuola", "settimana_bianca", "uscita_didattica", "trasporto",
                     "servizi_accessori"]
SERVICE_ONLY = {"trasporto", "servizi_accessori"}
# Categorie che per definizione riguardano la scuola: non serve un altro segnale sul destinatario.
SCHOOL_BY_DEFINITION = {"viaggio_istruzione", "uscita_didattica", "campo_scuola", "pcto_estero", "mobilita_erasmus",
                        "stage_linguistico"}

CPV_CATEGORY = {
    "63516000": "viaggio_istruzione", "63510000": "viaggio_istruzione", "63511000": "viaggio_istruzione",
    "63512000": "viaggio_istruzione", "63515000": "viaggio_istruzione", "79997000": "viaggio_istruzione",
    "80580000": "stage_linguistico",
    "60172000": "trasporto", "60130000": "trasporto",
    "55110000": "servizi_accessori", "55210000": "servizi_accessori", "55240000": "servizi_accessori",
    "63514000": "servizi_accessori",
}


# Gare grandi (utente 2026-12-14: "torniamo indietro con la decisione di scartare questi bandi grandi e
# rimettiamo nella ricerca"): accordi quadro Consip, centrali di committenza / CUC / soggetti aggregatori
# e procedure sopra la soglia UE dei servizi (140.000 EUR). Non si scartano piu come gia affidate.
BIG_VALUE_EUR = 140_000
BIG_AUTHORITY_RE = re.compile(
    r"\b(centrale unica|centrale di committenza|centrali di committenza|cuc|soggetto aggregatore|consip|"
    r"aria s ?p ?a|azienda regionale per l innovazione e gli acquisti|regione|citta metropolitana|provincia di|"
    r"unione (territoriale|dei comuni|montana))\b")


def is_big_tender(tender: dict, consip_aq: bool = False) -> bool:
    """Gara grande: AQ Consip, centrale di committenza/CUC/regione, o valore stimato oltre la soglia UE."""
    if consip_aq:
        return True
    value = tender.get("estimated_value")
    if value is not None and float(value) >= BIG_VALUE_EUR:
        return True
    name = norm_text(tender.get("authority_name") or "").replace("'", " ")
    return bool(name and BIG_AUTHORITY_RE.search(name))


@dataclass
class Classification:
    category: str
    is_relevant: bool
    confidence: float
    reasons: list[str] = field(default_factory=list)
    consip_aq: bool = False
    destinations: list[str] = field(default_factory=list)
    big: bool = False


@lru_cache
def _lists():
    kw = load_yaml("search/keywords.yaml")
    weak = [norm_text(t) for t in kw.get("weak_exclusions", [])]
    audience = [norm_text(t) for t in kw.get("audience_signals", [])]
    consip = [norm_text(t) for t in kw.get("consip_aq_signals", [])]
    return weak, audience, consip


@lru_cache
def _gazetteer() -> list[tuple[str, str]]:
    data = load_yaml("search/destinations.yaml")
    out: list[tuple[str, str]] = []
    for group in data.values():
        for name, variants in group.items():
            for v in variants:
                out.append((norm_text(v), name))
    # varianti piu lunghe prima, cosi "monaco di baviera" non diventa altro
    return sorted(out, key=lambda x: -len(x[0]))


def _has(text: str, term: str) -> bool:
    return bool(term) and f" {term} " in f" {text} "


def find_destinations(text: str | None) -> list[str]:
    t = norm_text(text)
    found: list[str] = []
    for variant, name in _gazetteer():
        if name not in found and _has(t, variant):
            found.append(name)
    return found


def _cpv_category(cpv_codes: list[str]) -> str | None:
    cats = [CPV_CATEGORY.get(c.split("-")[0]) for c in cpv_codes or []]
    cats = [c for c in cats if c]
    for c in CATEGORY_PRIORITY:
        if c in cats:
            return c
    return None


def classify(tender: dict) -> Classification:
    """tender: title, description, cpv_codes, is_school_authority, destinations (opzionale)."""
    text = f"{tender.get('title') or ''} {tender.get('description') or ''}"
    t = norm_text(text)
    weak, audience, consip = _lists()
    m = match(text)
    reasons: list[str] = []
    consip_aq = any(_has(t, s) for s in consip)
    dests = list(dict.fromkeys(list(tender.get("destinations") or []) + find_destinations(text)))

    big = is_big_tender(tender, consip_aq)
    if m.excluded_by:
        return Classification("non_pertinente", False, 0.9, [f"esclusione: '{m.excluded_by}'"], consip_aq, dests)
    awarded = awarded_reason(tender.get("title"))
    if awarded and not big:
        return Classification("non_pertinente", False, 0.85, [awarded], consip_aq, dests)

    kw_cats = [c for c in CATEGORY_PRIORITY if c in m.categories]
    cpv_cat = _cpv_category(tender.get("cpv_codes") or [])
    weak_hit = next((w for w in weak if _has(t, w)), None)
    if weak_hit and set(kw_cats) <= SERVICE_ONLY:
        return Classification("non_pertinente", False, 0.85,
                               [f"esclusione: '{weak_hit}' senza riferimenti a viaggi o uscite"], consip_aq, dests)

    if kw_cats:
        category = kw_cats[0]
        reasons.append(f"parole chiave: {', '.join(m.terms)}")
        confidence = 0.95 if cpv_cat else 0.85
        if cpv_cat:
            reasons.append(f"CPV coerente ({cpv_cat})")
    elif cpv_cat:
        category = cpv_cat
        confidence = 0.6
        reasons.append(f"solo CPV ({', '.join(tender.get('cpv_codes') or [])}): da verificare")
    else:
        return Classification("non_pertinente", False, 0.7, ["nessuna parola chiave o CPV pertinente"],
                               consip_aq, dests)

    is_school = bool(tender.get("is_school_authority"))
    signal = next((a for a in audience if _has(t, a)), None)
    if not signal and set(kw_cats) & SCHOOL_BY_DEFINITION:
        signal = next(term for cat, term in zip(m.categories, m.terms) if cat in SCHOOL_BY_DEFINITION)
    if not is_school and not signal:
        return Classification("non_pertinente", False, 0.7,
                              reasons + ["non risulta destinato a scuole o studenti"], consip_aq, dests)
    reasons.append("stazione appaltante scolastica" if is_school else f"destinatari scolastici: '{signal}'")
    if big:
        # utente 2026-12-14: le gare grandi tornano nella ricerca (prima, 2026-12-08, si scartavano)
        if consip_aq:
            reasons.append("gara grande: Accordo Quadro Consip (Turismo 85 non e nell'AQ)")
        else:
            reasons.append("gara grande: centrale di committenza, CUC o valore oltre 140.000 EUR")
        if awarded:
            reasons.append(f"attenzione: {awarded.split(':')[0]}")
    if dests:
        reasons.append(f"destinazioni: {', '.join(dests)}")
    return Classification(category, True, confidence, reasons, consip_aq, dests, big)


_MONTHS = {m: i for i, m in enumerate(["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio",
                                        "agosto", "settembre", "ottobre", "novembre", "dicembre"], start=1)}
_MONTH_YEAR = re.compile(r"\b(" + "|".join(_MONTHS) + r")\s+(20\d\d)\b", re.I)
_YEAR_PAIR = re.compile(r"\b(20\d\d)\s*[/\-–]\s*(20\d\d|\d\d)\b")
_YEAR = re.compile(r"\b(20\d\d)\b")


@lru_cache
def _school_lists():
    kw = load_yaml("search/keywords.yaml")
    return ([norm_text(t) for t in kw.get("school_procurement_signals", [])],
            [norm_text(t) for t in kw.get("school_entry_exclusions", [])])


def _past_reference(text: str, today: date) -> str | None:
    """Anno o mese citato nel titolo gia passato (es. "Erasmus 2019-2022", "Malaga 8-14 marzo 2026")."""
    sy_start = today.year if today.month >= 9 else today.year - 1   # anno scolastico in corso
    years: list[int] = []
    rest = text
    for m in _YEAR_PAIR.finditer(text):
        a = int(m.group(1))
        b = int(m.group(2)) if len(m.group(2)) == 4 else 2000 + int(m.group(2))
        years.append(a if b == a + 1 else b)   # anno scolastico: conta l'inizio; intervallo: la fine
        rest = rest.replace(m.group(0), " ")
    years += [int(y) for y in _YEAR.findall(rest)]
    if not years:
        return None
    if max(years) < sy_start:
        return f"riferito al {max(years)}, anno gia passato"
    months = [(int(y), _MONTHS[mo.lower()]) for mo, y in _MONTH_YEAR.findall(text)]
    if months and max(years) <= max(y for y, _ in months) and max(months) < (today.year, today.month):
        y, mo = max(months)
        return f"riferito a {[k for k, v in _MONTHS.items() if v == mo][0]} {y}, gia passato"
    return None


def school_entry_problem(title: str | None, description: str | None, today: date,
                         has_deadline: bool = False) -> str | None:
    """Per le voci degli albi delle scuole: motivo per cui la voce non e una richiesta di offerte, oppure None.
    Una scadenza per le offerte letta dal documento vale come segno di procedura."""
    head = norm_text(title)
    full = norm_text(f"{title or ''} {description or ''}")
    signals, exclusions = _school_lists()
    for term in exclusions:
        if _has(head, term):
            return f"atto interno o informativo ('{term}'), non una richiesta di offerte"
    past = _past_reference(title or "", today)
    if past:
        return past
    if not has_deadline and not any(_has(full, s) for s in signals):
        return "nessun invito a presentare offerte (avviso, indagine di mercato, richiesta di preventivi...)"
    return None


@lru_cache
def _award_lists():
    kw = load_yaml("search/keywords.yaml")
    return ([norm_text(t) for t in kw.get("awarded_signals", [])],
            [norm_text(t) for t in kw.get("open_call_signals", [])])


def awarded_reason(title: str | None) -> str | None:
    """Titolo di un atto di affidamento o aggiudicazione (gara gia affidata), se non invita a presentare offerte."""
    head = norm_text(title).replace("'", " ")   # "l'affidamento diretto"
    awarded, open_call = _award_lists()
    hit = next((a for a in awarded if _has(head, a)), None)
    if hit and not any(_has(head, o) for o in open_call):
        return f"atto di affidamento ('{hit}') senza invito a presentare offerte: non partecipabile"
    return None
