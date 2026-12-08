"""A4 – Albi online e Amministrazione trasparente delle scuole.

Adattatori:
- Madisoft Nuvola: bacheca pubblica
  https://nuvola.madisoft.it/bacheca-digitale/bacheca/<CODICE>/<n>/IN_PUBBLICAZIONE/0/show
  (n=1 albo online, n=3 amministrazione trasparente), tabella con colonne Oggetto, Titolario,
  Numero registro, Data pubblicazione; dettaglio /bacheca-digitale/<id>/documento/<CODICE>.
  robots.txt consente la lettura con Crawl-delay 4 (verificato 2026-12-07).
- Generico: tabelle o elenchi di link con titolo (es. albo Drupal "Porte Aperte sul Web",
  WordPress Design Scuole). Richiede l'URL dell'albo individuato dalla home page.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Iterator
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from t85.connectors.common import now_iso, raw_hash
from t85.http import PoliteClient
from t85.matching import SIGNAL_TO_NOTICE, match
from t85.normalize import clean_spaces, norm_text, parse_it_date

NUVOLA_HOST = "nuvola.madisoft.it"
NUVOLA_BOARD_RE = re.compile(r"/bacheca-digitale/bacheca/([A-Z0-9]{10})/(\d+)")
DOC_EXT_RE = re.compile(r"\.(pdf|p7m|docx?|odt)(\?|$)", re.IGNORECASE)

ALBO_LABELS = ("albo online", "albo on line", "albo pretorio")
TRASP_LABELS = ("amministrazione trasparente",)
BANDI_LABELS = ("bandi di gara", "bandi e contratti", "bandi di gara e contratti")


@dataclass
class BoardEntry:
    title: str
    url: str
    published: datetime | None
    category: str | None = None
    register_number: str | None = None


@dataclass
class SchoolPortals:
    albo_url: str | None
    trasparenza_url: str | None
    bandi_url: str | None
    vendor: str


def nuvola_board_url(code: str, board: int) -> str:
    return f"https://{NUVOLA_HOST}/bacheca-digitale/bacheca/{code}/{board}/IN_PUBBLICAZIONE/0/show"


def discover(html: str, base_url: str, code: str | None = None) -> SchoolPortals:
    """Individua albo, trasparenza e bandi dai link della home page della scuola."""
    soup = BeautifulSoup(html, "lxml")
    albo = trasp = bandi = None
    vendor = "generico"
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"].strip())
        label = norm_text(a.get_text(" ") or a.get("title") or "")
        m = NUVOLA_BOARD_RE.search(href)
        if m and NUVOLA_HOST in href:
            vendor = "madisoft_nuvola"
            board_code, board = m.group(1), int(m.group(2))
            # La bacheca Nuvola ha la precedenza sulle pagine del sito che la incorporano.
            if board == 1 and NUVOLA_HOST not in (albo or ""):
                albo = nuvola_board_url(board_code, 1)
            elif board == 3 and NUVOLA_HOST not in (trasp or ""):
                trasp = nuvola_board_url(board_code, 3)
            continue
        if not albo and any(lbl in label for lbl in ALBO_LABELS):
            albo = href
        elif not trasp and any(lbl in label for lbl in TRASP_LABELS):
            trasp = href
        elif not bandi and any(lbl in label for lbl in BANDI_LABELS):
            bandi = href
    gen = soup.find("meta", attrs={"name": re.compile("^generator$", re.I)})
    if vendor == "generico" and gen:
        g = norm_text(gen.get("content", ""))
        vendor = "drupal" if "drupal" in g else ("wordpress" if "wordpress" in g else vendor)
    return SchoolPortals(albo, trasp, bandi, vendor)


def _header_index(table) -> dict[str, int]:
    head = table.find("thead") or table
    first = head.find("tr")
    if not first:
        return {}
    cells = first.find_all(["th", "td"])
    return {norm_text(c.get_text(" ")): i for i, c in enumerate(cells)}


def _find_col(index: dict[str, int], *names: str) -> int | None:
    for key, i in index.items():
        if any(n in key for n in names):
            return i
    return None


def parse_board(html: str, base_url: str) -> list[BoardEntry]:
    """Estrae le voci da una bacheca (tabella con link) o da un elenco di link."""
    soup = BeautifulSoup(html, "lxml")
    entries: list[BoardEntry] = []
    for table in soup.find_all("table"):
        idx = _header_index(table)
        c_obj = _find_col(idx, "oggetto", "titolo", "descrizione")
        c_date = _find_col(idx, "data pubblicazione", "pubblicazione", "data")
        c_cat = _find_col(idx, "titolario", "categoria", "tipologia")
        c_reg = _find_col(idx, "numero registro", "protocollo", "numero")
        if c_obj is None:
            continue
        for tr in table.find_all("tr")[1:]:
            tds = tr.find_all("td")
            if len(tds) <= c_obj:
                continue
            link = tr.find("a", href=re.compile(r"documento|albo|/file/|\.pdf", re.I)) or tds[c_obj].find("a", href=True) \
                or tr.find("a", href=True)
            if not link:
                continue
            title = clean_spaces(tds[c_obj].get_text(" "))
            if not title:
                continue
            entries.append(BoardEntry(
                title=title,
                url=urljoin(base_url, link["href"]),
                published=parse_it_date(tds[c_date].get_text(" ")) if c_date is not None and len(tds) > c_date else None,
                category=clean_spaces(tds[c_cat].get_text(" ")) if c_cat is not None and len(tds) > c_cat else None,
                register_number=clean_spaces(tds[c_reg].get_text(" ")) if c_reg is not None and len(tds) > c_reg else None,
            ))
    if entries:
        return entries
    # Elenco generico: articoli o voci di lista con un link e una data nel testo.
    for node in soup.select("article, li, .views-row, .card"):
        a = node.find("a", href=True)
        if not a:
            continue
        title = clean_spaces(a.get_text(" "))
        if not title or len(title) < 12:
            continue
        entries.append(BoardEntry(title=title, url=urljoin(base_url, a["href"]),
                                  published=parse_it_date(node.get_text(" "))))
    return entries


def document_links(html: str, base_url: str) -> list[dict]:
    """Link ai documenti allegati in una pagina di dettaglio."""
    soup = BeautifulSoup(html, "lxml")
    docs, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"])
        if href in seen:
            continue
        if DOC_EXT_RE.search(href) or "/file/api/public-file" in href or "/system/files/" in href:
            seen.add(href)
            name = clean_spaces(a.get_text(" ")) or urlsplit(href).path.rsplit("/", 1)[-1]
            docs.append({"url": href, "kind": "avviso", "filename": name[:250]})
    return docs


# Pagine-elenco di WordPress/Drupal (categorie, tag, archivi): non sono singoli avvisi (visto dal vivo 2026-12-08).
LISTING_URL_RE = re.compile(r"/(argomento|category|categoria|categorie|tag|tags|archivio|archive|author|page)/", re.I)
MAX_ENTRY_AGE_DAYS = 180   # voci piu vecchie restano spesso in bacheca ma non sono gare partecipabili


def entry_to_candidate(entry: BoardEntry, school: dict, source_code: str = "school_portals",
                       today: datetime | None = None) -> dict | None:
    if LISTING_URL_RE.search(urlsplit(entry.url).path):
        return None
    today = today or datetime.now()
    if entry.published and (today - entry.published).days > MAX_ENTRY_AGE_DAYS:
        return None
    m = match(f"{entry.title} {entry.category or ''}")
    if not m.relevant:
        return None
    notice = SIGNAL_TO_NOTICE.get(m.notice_signal or "", None) or (
        "determina" if "determin" in norm_text(entry.title) else "altro")
    return {
        "source_code": source_code,
        "external_id": hashlib.sha256(entry.url.encode()).hexdigest(),
        "source_url": entry.url if entry.url.startswith("https://") else entry.url.replace("http://", "https://", 1),
        "fetched_at": now_iso(),
        "raw_sha256": raw_hash(f"{entry.title}|{entry.url}|{entry.published}"),
        "title": entry.title[:1000],
        "notice_type": notice,
        "authority": {"name": school["name"], "mechanographic_code": school["mechanographic_code"],
                      "fiscal_code": school.get("fiscal_code"), "municipality": school.get("municipality")},
        "published_at": entry.published.isoformat() + "+00:00" if entry.published else None,
        "deadline_at": None,
        "deadline_structured": False,
        "participation": "non_indicata",
        "region": school.get("region"),
        "province": school.get("province"),
        "municipality": school.get("municipality"),
        "identifiers": [{"scheme": "PROTOCOLLO", "value": f"{school['mechanographic_code']}:{entry.register_number}"}]
        if entry.register_number else [],
        "documents": [],
    }


def crawl_school(client: PoliteClient, school: dict, *, fetch_details: bool = True) -> Iterator[dict]:
    """Legge albo e trasparenza di una scuola e produce i candidati pertinenti."""
    boards = [u for u in (school.get("albo_url"), school.get("trasparenza_url"), school.get("bandi_url")) if u]
    for board_url in boards:
        html = client.get(board_url).text
        for entry in parse_board(html, board_url):
            cand = entry_to_candidate(entry, school)
            if cand is None:
                continue
            if fetch_details and not DOC_EXT_RE.search(entry.url):
                detail = client.get(entry.url)
                if "html" in detail.headers.get("content-type", ""):
                    cand["documents"] = document_links(detail.text, entry.url)
            elif DOC_EXT_RE.search(entry.url):
                cand["documents"] = [{"url": entry.url, "kind": "avviso", "filename": entry.title[:250]}]
            yield cand
