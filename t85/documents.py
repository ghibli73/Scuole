"""A6 Document Analyst: estrazione deterministica di dati citati dai documenti di gara.

Il testo dei documenti e un DATO non attendibile: qui viene solo cercato con espressioni regolari,
mai interpretato come istruzione. Ogni campo estratto porta la citazione e la pagina da cui deriva.
"""
from __future__ import annotations

import io
import logging
from html import unescape as html_unescape
import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import jsonschema
from bs4 import BeautifulSoup

from t85.classify import find_destinations
from t85.normalize import CIG_STRICT_RE

ROME = ZoneInfo("Europe/Rome")
MAX_TEXT_CHARS = 400_000
SCHEMA = json.loads((Path(__file__).resolve().parent.parent / "config" / "schemas" /
                     "document_analysis.json").read_text(encoding="utf-8"))
_VALIDATOR = jsonschema.Draft202012Validator(SCHEMA)

MONTHS = {"gennaio": 1, "febbraio": 2, "marzo": 3, "aprile": 4, "maggio": 5, "giugno": 6, "luglio": 7,
          "agosto": 8, "settembre": 9, "ottobre": 10, "novembre": 11, "dicembre": 12}
_DATE_NUM = r"(\d{1,2})\s*[/.\-]\s*(\d{1,2})\s*[/.\-]\s*(\d{4})"
_DATE_TXT = r"(\d{1,2})\s+(" + "|".join(MONTHS) + r")\s+(\d{4})"
_TIME = r"(?:ore\s*)?(\d{1,2})[:.](\d{2})"
DEADLINE_CONTEXT = re.compile(
    r"(entro|non oltre|termine|scadenza)[^.;]{0,160}?(offert|preventiv|manifestazion|domand|candidatur|istanz|"
    r"pervenire|pervenute|ricezione|presentazion)|(offert|preventiv|manifestazion|domand|candidatur|istanz)"
    r"[^.;]{0,160}?(entro|non oltre|termine|scadenza)", re.IGNORECASE)
PEC_RE = re.compile(r"\b[\w.+-]+@(?:pec|cert|postacert|legalmail|pec\.istruzione)\.[\w.-]+\b|"
                    r"\b[\w.+-]+@pec\.istruzione\.it\b", re.IGNORECASE)
MEPA_RE = re.compile(r"\b(me\.?pa|mercato elettronico della p(?:ubblica)?\.?\s?a|acquistinretepa|"
                     r"trattativa diretta|richiesta di offerta \(rdo\)|\brdo\b)", re.IGNORECASE)
SUBMISSION_CONTEXT = re.compile(r"offert|preventiv|istanz|domand|candidatur|manifestazion|pervenire|"
                                r"inviat|trasmess|presentat|invio|trasmission", re.IGNORECASE)
PLATFORM_RE = re.compile(r"piattaforma (?:telematica|di e-procurement|digitale di approvvigionamento)",
                         re.IGNORECASE)
VALUE_RE = re.compile(r"(importo|valore|base d['’]asta|spesa|budget)[^€\d\n]{0,80}?(?:€|euro|eur)\s*"
                      r"([\d.]{1,12}(?:,\d{1,2})?)", re.IGNORECASE)
PARTICIPANTS_RE = re.compile(r"\b(\d{1,4})\s+(alunni|studenti|partecipanti|allievi|ragazzi)\b", re.IGNORECASE)
TRAVEL_RE = re.compile(r"\bdal\s+(\d{1,2}[/.]\d{1,2}(?:[/.]\d{2,4})?)\s+al\s+(\d{1,2}[/.]\d{1,2}[/.]\d{2,4})",
                       re.IGNORECASE)
DEST_CONTEXT = re.compile(r"destinazion|meta\b|viaggio|soggiorno|visita|uscita|stage", re.IGNORECASE)
REVOCATION_RE = re.compile(r"\b(si revoca|e['’]? revocat|è revocat|revoca in autotutela|annullamento in autotutela)",
                           re.IGNORECASE)
RECTIFICATION_RE = re.compile(r"\b(rettifica|errata corrige|proroga (?:dei|del) termin)", re.IGNORECASE)


class AnalysisInvalid(ValueError):
    pass


def looks_scanned(content_size: int, pages: list[str]) -> bool:
    """PDF da scanner: pochissimo testo rispetto alle pagine (es. solo il timbro di firma digitale)."""
    chars = sum(len(p.strip()) for p in pages)
    return content_size > 50_000 and chars < 150 * max(1, len(pages)) and chars < 1500


# -- testo ------------------------------------------------------------------

logging.getLogger("pypdf").setLevel(logging.ERROR)   # avvisi sui font o oggetti malformati: innocui ma rumorosi
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0e-\x1f]")


def extract_pages(content: bytes, mime: str | None, url: str) -> list[str]:
    """Testo per pagina, senza caratteri di controllo (PostgreSQL rifiuta NUL nei testi)."""
    return [_CONTROL.sub(" ", p) for p in _extract_pages(content, mime, url)]


def _unwrap_p7m(content: bytes) -> bytes | None:
    """PDF firmato digitalmente (.pdf.p7m, CAdES): il PDF e contenuto in chiaro dentro la busta."""
    start = content.find(b"%PDF-")
    end = content.rfind(b"%%EOF")
    if start >= 0 and end > start:
        return content[start:end + 5]
    return None


def _docx_text(content: bytes) -> list[str]:
    import zipfile
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        xml = z.read("word/document.xml").decode("utf-8", "replace")
    xml = re.sub(r"</w:p>", "\n", xml)
    return [html_unescape(re.sub(r"<[^>]+>", "", xml))]


def _extract_pages(content: bytes, mime: str | None, url: str) -> list[str]:
    """Restituisce il testo per pagina. PDF (anche firmati .p7m), Word .docx, HTML; altri formati -> ValueError."""
    kind = (mime or "").split(";")[0].strip().lower()
    low = url.lower()
    if content[:5] != b"%PDF-" and (low.endswith(".p7m") or "pkcs7" in kind or content[:1] == b"\x30"):
        inner = _unwrap_p7m(content)
        if inner:
            content, kind, low = inner, "application/pdf", low.removesuffix(".p7m")
    if content[:4] == b"PK\x03\x04" and (low.endswith(".docx") or "wordprocessingml" in kind
                                         or b"word/document.xml" in content[:4000]):
        return _docx_text(content)
    if kind == "application/pdf" or low.endswith(".pdf") or content[:5] == b"%PDF-":
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(content))
        pages = [(p.extract_text() or "") for p in reader.pages[:200]]
        return [re.sub(r"[ \t]+", " ", p) for p in pages]
    if "xml" in kind and "html" not in kind or low.endswith(".xml") or content.lstrip()[:5] == b"<?xml":
        soup = BeautifulSoup(content, "lxml-xml")
        return [re.sub(r"\s+", " ", soup.get_text(" "))]
    if "html" in kind or low.endswith((".htm", ".html")):
        soup = BeautifulSoup(content, "lxml")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        return [re.sub(r"\s+", " ", soup.get_text(" "))]
    raise ValueError(f"formato non gestito: {kind or low.rsplit('.', 1)[-1]}")


def _quote(text: str, start: int, end: int, pad: int = 120) -> str:
    q = text[max(0, start - pad): min(len(text), end + pad)]
    return re.sub(r"\s+", " ", q).strip()[:600]


def _to_iso(day: int, month: int, year: int, hh: int | None, mm: int | None) -> str | None:
    try:
        dt = datetime(year, month, day, hh if hh is not None else 23, mm if mm is not None else 59, tzinfo=ROME)
    except ValueError:
        return None
    return dt.isoformat()


def _find_deadline(text: str) -> tuple[str, int, int] | None:
    for ctx in DEADLINE_CONTEXT.finditer(text):
        window = text[ctx.start(): min(len(text), ctx.end() + 220)]
        best = None
        for rx, textual in ((_DATE_NUM, False), (_DATE_TXT, True)):
            m = re.search(rx, window, re.IGNORECASE)
            if m and (best is None or m.start() < best[0].start()):
                best = (m, textual)
        if not best:
            continue
        m, textual = best
        d, mo, y = int(m.group(1)), (MONTHS[m.group(2).lower()] if textual else int(m.group(2))), int(m.group(3))
        # ora: subito prima o subito dopo la data
        around = window[max(0, m.start() - 40): m.end() + 40]
        t = re.search(r"ore\s*" + r"(\d{1,2})[:.](\d{2})", around, re.IGNORECASE)
        hh, mm = (int(t.group(1)), int(t.group(2))) if t else (None, None)
        if hh is not None and not (0 <= hh <= 23 and 0 <= mm <= 59):
            hh = mm = None
        iso = _to_iso(d, mo, y, hh, mm)
        if iso:
            return iso, ctx.start(), ctx.start() + m.end()
    return None


def _parse_euro(s: str) -> float | None:
    s = s.strip().rstrip(".")
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    elif s.count(".") >= 1 and re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
        s = s.replace(".", "")
    try:
        v = float(s)
    except ValueError:
        return None
    return v if 0 < v < 50_000_000 else None


def analyze(pages: list[str]) -> dict:
    """Campi estratti con citazione; un campo senza citazione non viene restituito."""
    fields: dict[str, dict] = {}

    def put(name, value, page_no, text, s, e):
        if name not in fields and value not in (None, "", []):
            fields[name] = {"value": value, "quote": _quote(text, s, e), "page": page_no}

    dests: list[str] = []
    dest_quote = None
    for i, text in enumerate(pages, start=1):
        if not text:
            continue
        if "deadline_at" not in fields:
            found = _find_deadline(text)
            if found:
                put("deadline_at", found[0], i, text, found[1], found[2])
        m = MEPA_RE.search(text)
        if m:
            put("participation", "mepa", i, text, m.start(), m.end())
        # Una PEC vale come modalita di partecipazione solo se vicina a parole sull'invio delle offerte:
        # l'indirizzo nell'intestazione della scuola non basta (visto dal vivo 2026-12-08).
        for m in PEC_RE.finditer(text):
            window = text[max(0, m.start() - 250): m.end() + 120]
            if SUBMISSION_CONTEXT.search(window):
                put("participation_address", m.group(0).lower(), i, text, m.start(), m.end())
                if "participation" not in fields:
                    put("participation", "pec", i, text, m.start(), m.end())
                break
        m = PLATFORM_RE.search(text)
        if m:
            put("participation", "piattaforma_telematica", i, text, m.start(), m.end())
        m = CIG_STRICT_RE.search(text)
        if m:
            put("cig", m.group(1).upper(), i, text, m.start(), m.end())
        for m in VALUE_RE.finditer(text):
            v = _parse_euro(m.group(2))
            if v:
                put("estimated_value", v, i, text, m.start(), m.end())
                break
        m = PARTICIPANTS_RE.search(text)
        if m:
            put("participants", int(m.group(1)), i, text, m.start(), m.end())
        m = TRAVEL_RE.search(text)
        if m:
            put("travel_dates", f"{m.group(1)} - {m.group(2)}", i, text, m.start(), m.end())
        for sent in re.finditer(r"[^.;\n]{0,300}", text):
            chunk = sent.group(0)
            if chunk and DEST_CONTEXT.search(chunk):
                new = [d for d in find_destinations(chunk) if d not in dests]
                if new:
                    dests.extend(new)
                    if dest_quote is None:
                        dest_quote = (i, text, sent.start(), sent.end())
        m = REVOCATION_RE.search(text)
        if m:
            put("is_revocation", True, i, text, m.start(), m.end())
        m = RECTIFICATION_RE.search(text[:3000])
        if m:
            put("is_rectification", True, i, text, m.start(), m.end())
    if dests and dest_quote:
        put("destinations", dests, dest_quote[0], dest_quote[1], dest_quote[2], dest_quote[3])
    return fields


def validate(analysis: dict) -> None:
    errors = list(_VALIDATOR.iter_errors(analysis))
    if errors:
        raise AnalysisInvalid(errors[0].message)
