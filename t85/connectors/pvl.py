"""A1 – ANAC Piattaforma Pubblicita a Valore Legale.

Struttura della risposta rilevata dal vivo il 7-8/12/2026 (vedi docs/fonti.md):
content[].{idAvviso, idAppalto, tipologia, dataPubblicazione, dataScadenza, oscurato,
templates[0].template.{metadata.descrizione, sections[SEZ. A|B|C]}}.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

from t85.connectors.common import PILOT_REGIONS, cpv_code_for, load_yaml, now_iso, raw_hash
from t85.http import PoliteClient
from t85.normalize import clean_spaces, parse_iso, province_from_name

ENDPOINT = "https://pubblicitalegale.anticorruzione.it/api/v0/avvisi-full-text-specializzata"
NOTICE_TYPES = {
    "BANDI": "bando",
    "INDAGINI_DI_MERCATO_SOTTO_SOGLIA": "indagine_mercato",
    "RISULTATI": "esito",
    "MODIFICHE_CONTRATTUALI": "modifica_contrattuale",
}


class SchemaChanged(Exception):
    """La struttura della risposta non corrisponde a quella attesa."""


ROME = ZoneInfo("Europe/Rome")


def _local(value):
    """ANAC scrive l'ora italiana con il suffisso Z (es. 23:59Z = 23:59 a Roma): si reinterpreta in ora italiana."""
    dt = parse_iso(value)
    if dt is not None and dt.utcoffset() is not None and dt.utcoffset().total_seconds() == 0:
        dt = dt.replace(tzinfo=ROME)
    return dt


def build_url(prefix: str, start: datetime, end: datetime, page: int, page_size: int = 100) -> str:
    params = {
        "page": page, "pageSize": page_size,
        "dataPubblicazioneStart": start.strftime("%d/%m/%Y"),
        "dataPubblicazioneEnd": end.strftime("%d/%m/%Y"),
        "cpv": prefix, "sortField": "dataPubblicazione", "sortDirection": "desc", "operatore": "AND",
    }
    return f"{ENDPOINT}?{urlencode(params)}"


def _section(template: dict, letter: str) -> dict:
    for s in template.get("sections", []):
        if str(s.get("name", "")).upper().startswith(f"SEZ. {letter}"):
            return s
    return {}


def parse_item(item: dict, page_url: str) -> dict | None:
    """Converte un avviso PVL in candidato. None se oscurato o non convertibile."""
    for key in ("idAvviso", "tipologia", "templates"):
        if key not in item:
            raise SchemaChanged(f"campo mancante: {key}")
    if item.get("oscurato"):
        return None
    template = (item["templates"] or [{}])[0].get("template", {})
    meta = template.get("metadata", {}) or {}
    sez_a, sez_b, sez_c = (_section(template, x) for x in "ABC")
    soggetti = (sez_a.get("fields") or {}).get("soggetti_sa") or []
    if not soggetti:
        return None
    sa = soggetti[0]
    fields_b = sez_b.get("fields") or {}
    items = sez_c.get("items") or []

    lots, deadlines, municipalities, provinces, cpvs = [], [], [], [], []
    for i, it in enumerate(items, start=1):
        cpv = cpv_code_for(it.get("cpv"))
        if cpv:
            cpvs.append(cpv)
        dl = _local(it.get("termine_ricezione") or it.get("termine_invito"))
        if dl:
            deadlines.append(dl)
        if it.get("luogo_istat"):
            municipalities.append(it["luogo_istat"].title())
        sigla, _ = province_from_name(it.get("luogo_nuts"))
        if sigla:
            provinces.append(sigla)
        lots.append({
            "lot_number": str(i),
            "title": clean_spaces(it.get("descrizione")),
            "cig": (it.get("cig") or None),
            "estimated_value": it.get("valore_complessivo_stimato"),
            "cpv_code": cpv,
        })

    deadline = _local(item.get("dataScadenza")) or (min(deadlines) if deadlines else None)
    link = fields_b.get("documenti_di_gara_link") or next(
        (it.get("documenti_di_gara_link") for it in items if it.get("documenti_di_gara_link")), None)
    host = urlsplit(link).netloc if link else ""
    participation = "mepa" if host.endswith("acquistinretepa.it") else ("piattaforma_telematica" if link else "non_indicata")
    province = provinces[0] if provinces else None
    region = province_from_name(province)[1] if province else None
    values = [lot["estimated_value"] for lot in lots if isinstance(lot["estimated_value"], (int, float))]
    descr = clean_spaces(meta.get("descrizione")) or ""
    title = clean_spaces(meta.get("titolo")) or descr[:500] or "(senza oggetto)"

    cand = {
        "source_code": "anac_pvl",
        "external_id": item["idAvviso"],
        "source_url": page_url,
        "fetched_at": now_iso(),
        "raw_sha256": raw_hash(item),
        "title": title,
        "description": descr or None,
        "notice_type": NOTICE_TYPES.get(item["tipologia"], "altro"),
        "procedure_type": fields_b.get("tipo_procedura_aggiudicazione"),
        "authority": {
            "name": sa.get("denominazione_amministrazione") or "(stazione appaltante non indicata)",
            "fiscal_code": sa.get("codice_fiscale") or None,
            "municipality": municipalities[0] if municipalities else None,
        },
        "published_at": item.get("dataPubblicazione"),
        "deadline_at": deadline.isoformat() if deadline else None,
        "deadline_structured": deadline is not None,
        "participation": participation,
        "participation_url": link,
        "estimated_value": round(sum(values), 2) if values else None,
        "cpv_codes": sorted(set(cpvs)),
        "identifiers": [{"scheme": "PVL_APPALTO", "value": item["idAppalto"]}] if item.get("idAppalto") else [],
        "lots": [lot for lot in lots if lot["cig"] or lot["title"]],
        "region": region,
        "province": province,
        "municipality": municipalities[0] if municipalities else None,
        "execution_place": ", ".join(sorted(set(municipalities))) or None,
        # pagina dei documenti di gara: A6 la analizza solo se robots.txt della piattaforma lo consente
        "documents": [{"url": link, "kind": "avviso", "filename": None}]
        if link and link.startswith("https://") and not host.endswith("acquistinretepa.it") else [],
    }
    if cand["authority"]["fiscal_code"] and not cand["authority"]["fiscal_code"].isalnum():
        cand["authority"]["fiscal_code"] = None
    return cand


def fetch(client: PoliteClient, *, now: datetime | None = None, lookback_hours: int = 72,
          page_size: int = 100, max_pages: int = 200, prefixes: list[str] | None = None,
          known_school_cf: Callable[[str], bool] = lambda cf: False,
          province_for_municipality: Callable[[str], str | None] = lambda m: None) -> Iterator[dict]:
    """Interroga PVL per ogni prefisso CPV e produce i candidati delle regioni pilota (o di scuole note)."""
    now = now or datetime.now(timezone.utc)
    start = now - timedelta(hours=lookback_hours)
    prefixes = prefixes or load_yaml("search/cpv.yaml")["pvl_prefixes"]
    seen: set[str] = set()
    pages = 0
    for prefix in prefixes:
        page = 0
        while pages < max_pages:
            url = build_url(prefix, start, now, page, page_size)
            data = client.get(url).json()
            pages += 1
            if not isinstance(data, dict) or "content" not in data:
                raise SchemaChanged("risposta senza 'content'")
            content = data["content"] or []
            for item in content:
                if item.get("idAvviso") in seen:
                    continue
                seen.add(item.get("idAvviso"))
                cand = parse_item(item, url)
                if cand is None:
                    continue
                if cand["region"] is None and cand["municipality"]:
                    sigla = province_for_municipality(cand["municipality"])
                    if sigla:
                        cand["province"] = sigla
                        cand["region"] = province_from_name(sigla)[1]
                cf = cand["authority"].get("fiscal_code")
                if cand["region"] in PILOT_REGIONS or (cf and known_school_cf(cf)):
                    yield cand
            total = int(data.get("count") or 0)
            page += 1
            if not content or page * page_size >= total:
                break
