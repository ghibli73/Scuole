"""Lavori pianificati degli agenti. Ogni lavoro riceve connessione e run e restituisce un riepilogo.

Le scritture sulle procedure passano sempre dal Database Writer o dalle funzioni SQL controllate.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup
from psycopg import Connection
from psycopg.types.json import Jsonb

from t85.alerts import raise_alert
from t85.connectors import mim, pvl, schools, ted
from t85.http import (AccessError, AuthRequired, CaptchaDetected, PoliteClient, RobotsDenied,
                      SourceUnreachable)
from t85.normalize import norm_text
from t85.runs import Run
from t85.writer import DatabaseWriter

CONSIP_AQ_URL = "https://www.consip.it/bandi/aq-viaggi-di-istruzione-id-2919"
REGIONAL_PROBES = {
    "apptel_veneto": "https://appaltitelematici.regione.veneto.it/PortaleAppalti",
    "eappalti_fvg": "https://eappalti.regione.fvg.it/esop/guest/go/public/opportunity/current",
    "mepa_vetrina": "https://www.acquistinretepa.it/publicservices/vetrineservices/getAltriBandiRdoAperte",
}
SCHOOLS_PER_RUN = int(os.environ.get("T85_SCHOOLS_PER_RUN", "3000"))   # tutti gli albi leggibili (~1.000)
DISCOVER_PER_RUN = int(os.environ.get("T85_DISCOVER_PER_RUN", "1000"))
BACKUP_DIR = Path(os.environ.get("T85_BACKUP_DIR", "/backups"))
BACKUP_KEEP = int(os.environ.get("T85_BACKUP_KEEP", "14"))

ROME = ZoneInfo("Europe/Rome")
log = logging.getLogger(__name__)
JobFn = Callable[[Connection, Run, dict], dict]


def _submit_all(conn: Connection, run: Run, items) -> None:
    writer = DatabaseWriter(conn)
    for cand in items:
        res = writer.submit(cand, run.id)
        run.count(res.action)
        if res.action == "invalid":
            run.error(f"{cand.get('external_id')}: {res.detail}")


def _municipality_lookup(conn: Connection):
    muni = {r[0]: r[1] for r in conn.execute("SELECT name_norm, province FROM t85.municipalities").fetchall()}
    return lambda m: muni.get(norm_text(m))


PVL_LOOKBACK_HOURS = 72
PVL_MAX_LOOKBACK_HOURS = 24 * 60
TED_LOOKBACK_DAYS = 7
TED_MAX_LOOKBACK_DAYS = 90


def catchup_window(state: dict, now: datetime, default: timedelta, cap: timedelta) -> timedelta:
    """Finestra di ricerca: almeno quella standard, estesa fino all'ultima scansione riuscita (PC spento)."""
    last = state.get("window_end")
    if not last:
        return default
    try:
        last_dt = datetime.fromisoformat(last)
    except ValueError:
        return default
    # margine di 6 ore per gli avvisi pubblicati con data retroattiva
    return min(max(default, now - last_dt + timedelta(hours=6)), cap)


def job_anac_pvl(conn, run, state) -> dict:
    now = datetime.now(timezone.utc)
    window = catchup_window(state, now, timedelta(hours=PVL_LOOKBACK_HOURS),
                            timedelta(hours=PVL_MAX_LOOKBACK_HOURS))
    cfs = {r[0] for r in conn.execute(
        "SELECT fiscal_code FROM t85.authorities WHERE is_school AND fiscal_code IS NOT NULL").fetchall()}
    items = pvl.fetch(PoliteClient(min_interval=2), now=now,
                      lookback_hours=max(1, int(window.total_seconds() // 3600) + 1),
                      province_for_municipality=_municipality_lookup(conn),
                      known_school_cf=lambda cf: cf in cfs)
    _submit_all(conn, run, items)
    return {"window_end": now.isoformat(), "window_hours": round(window.total_seconds() / 3600)}


def job_ted(conn, run, state) -> dict:
    now = datetime.now(timezone.utc)
    window = catchup_window(state, now, timedelta(days=TED_LOOKBACK_DAYS), timedelta(days=TED_MAX_LOOKBACK_DAYS))
    _submit_all(conn, run, ted.fetch(PoliteClient(min_interval=1), now=now,
                                     lookback_days=max(1, window.days + 1)))
    return {"window_end": now.isoformat(), "window_days": window.days + 1}


def job_consip_watch(conn, run, state) -> dict:
    """A3: segnala variazioni della pagina pubblica dell'AQ Consip ID 2919."""
    html = PoliteClient(min_interval=5).get(CONSIP_AQ_URL).text
    soup = BeautifulSoup(html, "lxml")
    main = soup.find("main") or soup.body or soup
    text = " ".join(main.get_text(" ").split())
    digest = hashlib.sha256(text.encode()).hexdigest()
    run.items_seen += 1
    if state.get("consip_hash") and state["consip_hash"] != digest:
        raise_alert(conn, "cambio_stato", "info",
                    "La pagina dell'accordo quadro Consip Viaggi di istruzione (ID 2919) e cambiata: verificare "
                    f"lotti, massimali o proroghe. {CONSIP_AQ_URL}", f"consip_aq_2919:{digest}",
                    source_code="consip_aq_viaggi", run_id=run.id)
    return {"consip_hash": digest}


def _proximity_order_sql() -> str:
    """ORDER BY per vicinanza alla sede T85 (province_points di config/scoring.yaml): Udine per prima."""
    from t85.scoring import config as scoring_config

    pts = scoring_config()["components"]["proximity"]["province_points"]
    cases = " ".join(f"WHEN '{p}' THEN {int(v)}" for p, v in pts.items() if re.fullmatch(r"[A-Z]{2}", p))
    return f"(CASE province {cases} ELSE 0 END) DESC"


def _school_access_failure(conn, sid: int, code: str, exc: Exception, run) -> None:
    """Accesso negato (robots, login, CAPTCHA, 401/403): si rispetta e non si riprova.
    Sito irraggiungibile o errore temporaneo: si riprova nelle notti successive, al massimo 3 volte."""
    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    if isinstance(exc, (RobotsDenied, AuthRequired, CaptchaDetected)) or status in (401, 403):
        note = {RobotsDenied: "robots.txt non consente la lettura automatica",
                AuthRequired: "richiede accesso con credenziali",
                CaptchaDetected: "protetto da CAPTCHA"}.get(type(exc), f"il sito rifiuta le richieste automatiche ({status})")
        conn.execute("""UPDATE t85.schools SET crawl_allowed = false, crawl_note = %s, last_crawled_at = now()
                        WHERE id = %s""", (note + ": da consultare a mano", sid))
    else:
        note = f"non raggiungibile: {type(exc).__name__}" if isinstance(exc, (SourceUnreachable, httpx.TransportError)) \
            else f"errore: {type(exc).__name__}"
        if status == 404:
            note = "pagina non trovata (404)"
        conn.execute("""UPDATE t85.schools SET crawl_failures = crawl_failures + 1, crawl_note = %s,
                            crawl_allowed = CASE WHEN crawl_failures + 1 >= 3 THEN false ELSE crawl_allowed END,
                            last_crawled_at = now() WHERE id = %s""", (note, sid))
    run.error(f"{code}: {note}")


SCHOOLS_WORKERS = int(os.environ.get("T85_SCHOOLS_WORKERS", "8"))   # siti diversi in parallelo
SCHOOLS_PROGRESS_EVERY = 100


class _ThreadRun:
    """Contatori di un singolo thread, uniti al run principale alla fine (niente stato condiviso)."""

    def __init__(self, run_id: int):
        self.id = run_id
        self.items_seen = self.items_new = self.items_updated = 0
        self.errors: list[str] = []

    def count(self, action: str) -> None:
        self.items_seen += 1
        if action == "created":
            self.items_new += 1
        elif action in ("updated", "closed"):
            self.items_updated += 1

    def error(self, message: str) -> None:
        self.errors.append(message[:2000])


def _discover_school(conn, client, sid, code, site, run) -> None:
    try:
        if not client.allowed(site):
            raise RobotsDenied(site)
        resp = client.get(site)
        p = schools.discover(resp.text, str(resp.url), code)
        conn.execute(
            """UPDATE t85.schools SET crawl_allowed = true, albo_url = %s, trasparenza_url = %s,
                   portal_vendor = %s, last_crawled_at = now(), crawl_failures = 0,
                   crawl_note = CASE WHEN %s::text IS NULL AND %s::text IS NULL THEN 'albo non trovato nel sito'
                                     ELSE 'ok' END
               WHERE id = %s""",
            (p.albo_url, p.trasparenza_url, p.vendor, p.albo_url, p.trasparenza_url, sid))
    except Exception as exc:  # noqa: BLE001 – ogni esito e registrato sulla scuola
        _school_access_failure(conn, sid, code, exc, run)


def _crawl_school(conn, client, writer, sid, school, run) -> None:
    try:
        for cand in schools.crawl_school(client, school):
            res = writer.submit(cand, run.id)
            run.count(res.action)
            if res.action == "invalid":
                run.error(f"{school['mechanographic_code']}: {res.detail}")
        conn.execute("UPDATE t85.schools SET last_crawled_at = now(), crawl_failures = 0 WHERE id = %s", (sid,))
    except Exception as exc:  # noqa: BLE001
        _school_access_failure(conn, sid, school["mechanographic_code"], exc, run)


def _host_of(url: str | None) -> str:
    from urllib.parse import urlsplit
    return (urlsplit(url or "").netloc or "").lower().removeprefix("www.")


def _in_parallel(run_id: int, items: list, host_key, work, workers: int, label: str) -> list[_ThreadRun]:
    """Esegue work(conn, client, writer, item, trun) con piu thread. Le voci dello stesso sito vanno
    allo stesso thread, una dopo l'altra: l'intervallo minimo per sito (Crawl-delay) resta rispettato."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import psycopg

    groups: dict[str, list] = {}
    for it in items:
        groups.setdefault(host_key(it), []).append(it)
    ordered = sorted(groups.values(), key=len, reverse=True)  # i siti con piu scuole partono per primi
    done, lock, total = [0], threading.Lock(), len(items)
    dsn = os.environ["T85_DATABASE_URL"]

    def task(group):
        trun = _ThreadRun(run_id)
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("SET search_path = t85, public")
            client, writer = PoliteClient(min_interval=4), DatabaseWriter(c)
            for it in group:
                work(c, client, writer, it, trun)
                with lock:
                    done[0] += 1
                    if done[0] % SCHOOLS_PROGRESS_EVERY == 0 or done[0] == total:
                        log.info("%s: %d/%d scuole", label, done[0], total)
        return trun

    with ThreadPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(task, ordered))



def _merge(run, truns: list[_ThreadRun]) -> None:
    for t in truns:
        run.items_seen += t.items_seen
        run.items_new += t.items_new
        run.items_updated += t.items_updated
        for e in t.errors:
            run.error(e)


def job_schools(conn, run, state) -> dict:
    """A4: individua gli albi delle scuole non ancora esplorate, poi legge albi e trasparenza.
    Ordine: scuole statali vicine alla sede di Udine per prime. Con T85_SCHOOLS_WORKERS > 1 lavora in
    parallelo su siti diversi (prova generale), mai due richieste contemporanee allo stesso sito."""
    order = _proximity_order_sql()
    todo = conn.execute(
        f"""SELECT id, mechanographic_code, website FROM t85.schools
            WHERE website IS NOT NULL AND (crawl_allowed IS NULL OR
                  (crawl_allowed AND albo_url IS NULL AND trasparenza_url IS NULL
                   AND last_crawled_at < now() - interval '30 days'))
            ORDER BY last_crawled_at NULLS FIRST, {order}, is_state_school DESC, id LIMIT %s""",
        (DISCOVER_PER_RUN,)).fetchall()
    workers = SCHOOLS_WORKERS
    if workers > 1:
        _merge(run, _in_parallel(run.id, todo, lambda r: _host_of(r[2]),
                                 lambda c, cl, w, r, tr: _discover_school(c, cl, r[0], r[1], r[2], tr),
                                 workers, "ricerca albi"))
    else:
        client = PoliteClient(min_interval=4)
        for sid, code, site in todo:
            _discover_school(conn, client, sid, code, site, run)

    rows = conn.execute(
        f"""SELECT id, mechanographic_code, name, fiscal_code, region::text, province, municipality, albo_url,
                   trasparenza_url FROM t85.schools
            WHERE crawl_allowed AND (albo_url IS NOT NULL OR trasparenza_url IS NOT NULL)
            ORDER BY {order}, last_crawled_at NULLS FIRST LIMIT %s""", (SCHOOLS_PER_RUN,)).fetchall()
    cols = ["mechanographic_code", "name", "fiscal_code", "region", "province", "municipality", "albo_url",
            "trasparenza_url"]
    items = [(r[0], dict(zip(cols, r[1:]))) for r in rows]
    if workers > 1:
        _merge(run, _in_parallel(run.id, items, lambda it: _host_of(it[1]["albo_url"] or it[1]["trasparenza_url"]),
                                 lambda c, cl, w, it, tr: _crawl_school(c, cl, w, it[0], it[1], tr),
                                 workers, "lettura albi"))
    else:
        client, writer = PoliteClient(min_interval=4), DatabaseWriter(conn)
        for sid, school in items:
            _crawl_school(conn, client, writer, sid, school, run)
    log.info("scuole: %d esplorate, %d albi letti", len(todo), len(items))
    return {}


def school_year_for(today: datetime) -> tuple[str, str]:
    y = today.year if today.month >= 9 else today.year - 1
    return f"{y}{(y + 1) % 100:02d}", f"{y}0901"


def job_mim_refresh(conn, run, state) -> dict:
    year, snapshot = school_year_for(datetime.now(timezone.utc))
    client = PoliteClient(min_interval=2, max_bytes=400 * 1024 * 1024, timeout=300)
    for kind in ("statali", "paritarie"):
        text = client.get(mim.dataset_url(kind, year, snapshot)).content.decode("utf-8-sig", errors="replace")
        stats = mim.load(conn, mim.parse(text), state_schools=(kind == "statali"), school_year=year)
        run.items_seen += stats.in_scope
        run.items_updated += stats.institutes
    return {"mim_year": year}


def job_regional(conn, run, state) -> dict:
    """A5: ricontrolla robots.txt delle fonti disattivate; un cambiamento genera un'allerta, mai un'attivazione."""
    client = PoliteClient(min_interval=5)
    for code, url in REGIONAL_PROBES.items():
        try:
            allowed = client.allowed(url)
        except AccessError as exc:
            run.error(f"{code}: {type(exc).__name__}")
            continue
        run.items_seen += 1
        conn.execute("UPDATE t85.sources SET robots_checked_at = now() WHERE code = %s", (code,))
        if allowed:
            raise_alert(conn, "anomalia_admin", "info",
                        f"La fonte {code} ora consente l'accesso automatico secondo robots.txt ({url}). "
                        "Valutare l'attivazione.", f"robots_change:{code}:{datetime.now():%Y%m}",
                        source_code=code, run_id=run.id)
    return {}


def job_deadline_check(conn, run, state) -> dict:
    """A8: scadute, promozione delle verificate ad aperte."""
    expired = conn.execute("SELECT t85.expire_past_deadlines()").fetchone()[0]
    promoted = conn.execute("SELECT t85.promote_verified_tenders()").fetchone()[0]
    run.items_updated += expired + promoted
    run.log.append({"expired": expired, "promoted": promoted})
    return {}


def job_expiring_72h(conn, run, state) -> dict:
    """A8: controllo straordinario delle gare in scadenza entro 72 ore."""
    rows = conn.execute(
        "SELECT id, title, deadline_at, authority_name FROM t85.v_expiring_72h ORDER BY deadline_at").fetchall()
    for tid, title, deadline, authority in rows:
        run.items_seen += 1
        local = deadline.astimezone(ROME).strftime("%d/%m/%Y %H:%M")
        raise_alert(conn, "scadenza_72h", "warning", f"Scade il {local}: {title} – {authority}",
                    f"scadenza_72h:{tid}:{deadline.isoformat()}", tender_id=tid, run_id=run.id)
    return {}


def job_archive(conn, run, state) -> dict:
    n = conn.execute("SELECT t85.archive_closed_tenders()").fetchone()[0]
    run.items_updated += n
    return {}


def job_backup(conn, run, state) -> dict:
    """Backup giornaliero con pg_dump e rotazione."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    out = BACKUP_DIR / f"t85-{datetime.now():%Y%m%d-%H%M%S}.dump"
    dsn = os.environ["T85_DATABASE_URL"]
    subprocess.run(["pg_dump", "--format=custom", f"--file={out}", dsn], check=True, timeout=1800)
    dumps = sorted(BACKUP_DIR.glob("t85-*.dump"))
    for old in dumps[:-BACKUP_KEEP]:
        old.unlink()
    run.items_seen += 1
    run.log.append({"backup": out.name, "size": out.stat().st_size})
    return {}


DOCUMENTS_PER_RUN = int(os.environ.get("T85_DOCUMENTS_PER_RUN", "60"))
ACTIVE_STATUSES = ("da_verificare", "aperta", "sospesa")
MAX_UNDATED_AGE_DAYS = 120   # procedura senza scadenza nota e pubblicata da oltre 4 mesi: non piu attuale


def _https(url: str) -> str:
    return "https://" + url[len("http://"):] if url.startswith("http://") else url


def job_documents(conn, run, state) -> dict:
    """A6: scarica e analizza i documenti in attesa delle procedure attive (testo = dato, mai istruzioni)."""
    import httpx

    from t85 import documents as docs
    from t85.http import AuthRequired, CaptchaDetected, ResponseTooLarge, RobotsDenied, SourceUnreachable
    from t85.writer import AnalysisWriter

    aw = AnalysisWriter(conn)
    rows = conn.execute(
        """SELECT d.id, d.source_url, d.tender_id FROM t85.documents d JOIN t85.tenders t ON t.id = d.tender_id
           WHERE d.extraction_status = 'pending' AND t.status = ANY(%s)
           ORDER BY t.deadline_at NULLS LAST, d.id LIMIT %s""",
        (list(ACTIVE_STATUSES), DOCUMENTS_PER_RUN)).fetchall()
    client = PoliteClient(min_interval=4, max_bytes=25 * 1024 * 1024, timeout=90)
    for doc_id, url, tender_id in rows:
        run.items_seen += 1
        try:
            resp = client.get(_https(url))
            content = resp.content
            pages = docs.extract_pages(content, resp.headers.get("content-type"), str(resp.url))
        except (RobotsDenied,) as exc:
            aw.record_document_failure(doc_id, "skipped", f"robots.txt non consente: {exc}", retry=False)
            continue
        except (AuthRequired, CaptchaDetected) as exc:
            aw.record_document_failure(doc_id, "skipped", f"{type(exc).__name__}: {exc}", retry=False)
            raise_alert(conn, "anomalia_admin", "warning",
                        f"Documento non scaricabile senza accesso o con CAPTCHA (non aggirato): {url}",
                        f"doc_access:{doc_id}", tender_id=tender_id, run_id=run.id)
            continue
        except ResponseTooLarge:
            aw.record_document_failure(doc_id, "too_large", "oltre 25 MB", retry=False)
            continue
        except (SourceUnreachable, httpx.HTTPError) as exc:
            aw.record_document_failure(doc_id, "failed", f"{type(exc).__name__}: {exc}", retry=True)
            run.error(f"{url}: {type(exc).__name__}")
            continue
        except AccessError as exc:
            aw.record_document_failure(doc_id, "skipped", str(exc), retry=False)
            continue
        except Exception as exc:  # noqa: BLE001 – PDF danneggiati o formati non gestiti
            aw.record_document_failure(doc_id, "skipped", f"testo non estraibile: {type(exc).__name__}: {exc}",
                                       retry=False)
            continue
        if docs.looks_scanned(len(content), pages):
            aw.record_document_failure(doc_id, "skipped", "PDF scansionato: il testo e un'immagine, "
                                       "da leggere a mano (OCR non disponibile)", retry=False)
            continue
        text = "\n\f".join(pages)
        try:
            fields = docs.analyze(pages)
            conflicts = aw.apply_document(doc_id, mime=resp.headers.get("content-type"), size=len(content),
                                          sha256=hashlib.sha256(content).hexdigest(), text=text, fields=fields,
                                          run_id=run.id)
        except Exception as exc:  # noqa: BLE001 – un documento difettoso non ferma gli altri
            aw.record_document_failure(doc_id, "skipped", f"analisi non riuscita: {type(exc).__name__}: {exc}"[:500],
                                       retry=False)
            run.error(f"{url}: {type(exc).__name__}")
            continue
        run.items_updated += 1
        for i, msg in enumerate(conflicts):
            raise_alert(conn, "rettifica", "warning", msg, f"doc_conflict:{doc_id}:{i}",
                        tender_id=tender_id, run_id=run.id)
    return {}


def job_classify(conn, run, state) -> dict:
    """A7: classificazione e punteggio di tutte le procedure attive, poi promozione e nuove opportunita."""
    from t85 import scoring
    from t85.classify import RULESET_VERSION, classify, school_entry_problem
    from t85.writer import AnalysisWriter

    aw = AnalysisWriter(conn)
    rows = conn.execute(
        """SELECT t.id, t.title, t.description, t.cpv_codes, t.notice_type::text, t.participation::text,
                  t.estimated_value, t.deadline_at, t.deadline_verified, t.region::text, t.province,
                  t.destinations, a.is_school OR t.school_id IS NOT NULL,
                  EXISTS (SELECT 1 FROM t85.documents d WHERE d.tender_id = t.id),
                  EXISTS (SELECT 1 FROM t85.tender_identifiers i WHERE i.tender_id = t.id AND i.scheme = 'CIG')
                  OR EXISTS (SELECT 1 FROM t85.tender_lots l WHERE l.tender_id = t.id AND l.cig IS NOT NULL),
                  t.authority_id, t.status::text, t.first_seen_at, a.name, t.published_at, t.primary_source_url,
                  (SELECT code FROM t85.sources WHERE id = t.primary_source_id)
           FROM t85.tenders t JOIN t85.authorities a ON a.id = t.authority_id
           WHERE t.status = ANY(%s)""", (list(ACTIVE_STATUSES),)).fetchall()
    now = datetime.now(timezone.utc)
    cols = ("id", "title", "description", "cpv_codes", "notice_type", "participation", "estimated_value",
            "deadline_at", "deadline_verified", "region", "province", "destinations", "is_school_authority",
            "has_documents", "has_cig", "authority_id", "status", "first_seen_at", "authority_name",
            "published_at", "source_url", "source_code")
    results = []
    for row in rows:
        t = dict(zip(cols, row))
        run.items_seen += 1
        c = classify(t)
        if c.is_relevant and t["source_code"] == "school_portals":
            # stesse regole del crawler (FASE 7): voci vecchie e pagine-elenco non sono gare partecipabili
            from t85.connectors.schools import LISTING_URL_RE, MAX_ENTRY_AGE_DAYS
            from urllib.parse import urlsplit
            if t["published_at"] and (now - t["published_at"]).days > MAX_ENTRY_AGE_DAYS:
                c.is_relevant = False
                c.reasons = c.reasons + [f"avviso pubblicato il {t['published_at']:%d/%m/%Y}: troppo vecchio"]
            elif LISTING_URL_RE.search(urlsplit(t["source_url"] or "").path):
                c.is_relevant = False
                c.reasons = c.reasons + ["pagina-elenco del sito, non un singolo avviso"]
            else:
                problem = school_entry_problem(t["title"], t["description"], now.astimezone(ROME).date(),
                                               has_deadline=t["deadline_at"] is not None)
                if problem and not c.big:
                    c.is_relevant = False
                    c.reasons = c.reasons + [problem]
        if c.is_relevant and t["deadline_at"] is None:
            # utente 2026-12-08: niente gare gia affidate o vecchie. Senza scadenza contano la fonte e la data.
            if t["source_code"] == "ted":
                # utente 2026-12-14: le gare grandi TED restano nella ricerca, da verificare
                c.reasons = c.reasons + ["avviso TED senza termine per le offerte: verificare se e ancora aperto"]
            elif not c.big and t["published_at"] and (now - t["published_at"]).days > MAX_UNDATED_AGE_DAYS:
                c.is_relevant = False
                c.reasons = c.reasons + [f"pubblicato il {t['published_at']:%d/%m/%Y} senza scadenza: troppo vecchio"]
        results.append((t, c))

    # Stessa scuola, stesso oggetto (es. "decisione a contrarre" ripubblicata o con errata corrige): una sola scheda.
    same_entry: dict[tuple, list] = {}
    for t, c in results:
        if c.is_relevant and t["source_code"] == "school_portals":
            title = re.sub(r"\b(errata corrige|rettifica|aggiornamento|integrazione)\b", " ", norm_text(t["title"]))
            same_entry.setdefault((t["authority_id"], " ".join(title.split())[:120]), []).append((t, c))

    # Duplicati tra fonti (es. stesso bando su PVL e TED): stessa stazione appaltante e stesso giorno
    # di scadenza (per nome normalizzato: TED non riporta il codice fiscale). Resta la scheda piu completa (aperta, poi scadenza verificata, poi la prima vista).
    groups: dict[tuple, list] = {}
    for t, c in results:
        if c.is_relevant and t["deadline_at"]:
            key = (norm_text(t["authority_name"]), t["deadline_at"].astimezone(ROME).date())
            groups.setdefault(key, []).append((t, c))
    duplicate_of: dict = {}
    for members in list(groups.values()) + list(same_entry.values()):
        if len(members) < 2:
            continue
        members.sort(key=lambda tc: (tc[0]["status"] != "aperta", not tc[0]["deadline_verified"],
                                     tc[0]["first_seen_at"]))
        keep = members[0][0]
        for t, _ in members[1:]:
            duplicate_of[t["id"]] = keep

    for t, c in results:
        dup = duplicate_of.get(t["id"])
        if dup is not None:
            c.is_relevant = False
            c.reasons = c.reasons + [f"duplicato della scheda '{dup['title'][:80]}' (stessa stazione appaltante, "
                                     "stessa scadenza o stesso oggetto)"]
        s = scoring.score(t, category=c.category, is_relevant=c.is_relevant, consip_aq=c.consip_aq,
                          destinations=c.destinations, has_documents=t["has_documents"], has_cig=t["has_cig"],
                          now=now)
        out = {"tender_id": str(t["id"]), "classifier": "rules", "ruleset_version": RULESET_VERSION,
               "category": c.category, "is_relevant": c.is_relevant, "confidence": c.confidence,
               "reasons": c.reasons, "duplicate_of": str(dup["id"]) if dup else None, "score": s}
        if aw.record_classification(out, destinations=c.destinations, run_id=run.id) == "new_version":
            run.items_updated += 1
    # allerte "nuova opportunita" ancora aperte su schede ora scartate (es. duplicati): chiuse automaticamente
    conn.execute("""UPDATE t85.alerts al SET acknowledged_at = now() FROM t85.tenders t
                    WHERE al.tender_id = t.id AND al.kind = 'nuova_opportunita' AND al.acknowledged_at IS NULL
                      AND t.is_relevant IS FALSE""")
    promoted = conn.execute("SELECT t85.promote_verified_tenders()").fetchone()[0]
    new = conn.execute(
        """SELECT id, title, authority_name, deadline_at, score_total FROM t85.v_operational_tenders
           ORDER BY deadline_at""").fetchall()
    for tid, title, authority, deadline, score_total in new:
        local = deadline.astimezone(ROME).strftime("%d/%m/%Y %H:%M")
        if raise_alert(conn, "nuova_opportunita", "info",
                       f"Nuova gara ({score_total or 0}/100), scade il {local}: {title} – {authority}",
                       f"nuova:{tid}", tender_id=tid, run_id=run.id):
            run.items_new += 1
    run.log.append({"classified": len(rows), "promoted": promoted})
    return {}


def job_daily_digest(conn, run, state) -> dict:
    """Email giornaliera alle colleghe: nuove gare, scadenze 72 ore, novita sulle gare seguite."""
    from t85.notify import MailConfig, daily_digest

    status = daily_digest(conn, cfg=MailConfig.from_env())
    run.log.append({"email": status})
    if status == "inviata":
        run.items_new += 1
    return {}


JOBS: dict[str, JobFn] = {
    "daily_digest": job_daily_digest,
    "documents_analyze": job_documents,
    "classify_score": job_classify,
    "anac_pvl_scan": job_anac_pvl,
    "ted_scan": job_ted,
    "consip_watch": job_consip_watch,
    "schools_crawl": job_schools,
    "mim_registry_refresh": job_mim_refresh,
    "regional_scan": job_regional,
    "deadline_check": job_deadline_check,
    "expiring_72h_check": job_expiring_72h,
    "archive_closed": job_archive,
    "db_backup": job_backup,
}
