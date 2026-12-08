"""Lavori pianificati degli agenti. Ogni lavoro riceve connessione e run e restituisce un riepilogo.

Le scritture sulle procedure passano sempre dal Database Writer o dalle funzioni SQL controllate.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from bs4 import BeautifulSoup
from psycopg import Connection
from psycopg.types.json import Jsonb

from t85.alerts import raise_alert
from t85.connectors import mim, pvl, schools, ted
from t85.http import AccessError, PoliteClient
from t85.normalize import norm_text
from t85.runs import Run
from t85.writer import DatabaseWriter

CONSIP_AQ_URL = "https://www.consip.it/bandi/aq-viaggi-di-istruzione-id-2919"
REGIONAL_PROBES = {
    "apptel_veneto": "https://appaltitelematici.regione.veneto.it/PortaleAppalti",
    "eappalti_fvg": "https://eappalti.regione.fvg.it/esop/guest/go/public/opportunity/current",
    "mepa_vetrina": "https://www.acquistinretepa.it/publicservices/vetrineservices/getAltriBandiRdoAperte",
}
SCHOOLS_PER_RUN = int(os.environ.get("T85_SCHOOLS_PER_RUN", "400"))
DISCOVER_PER_RUN = int(os.environ.get("T85_DISCOVER_PER_RUN", "300"))
BACKUP_DIR = Path(os.environ.get("T85_BACKUP_DIR", "/backups"))
BACKUP_KEEP = int(os.environ.get("T85_BACKUP_KEEP", "14"))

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


def job_schools(conn, run, state) -> dict:
    """A4: individua gli albi delle scuole non ancora esplorate, poi legge albi e trasparenza."""
    client = PoliteClient(min_interval=4)
    todo = conn.execute(
        """SELECT id, mechanographic_code, website FROM t85.schools
           WHERE website IS NOT NULL AND (crawl_allowed IS NULL OR
                 (crawl_allowed AND albo_url IS NULL AND trasparenza_url IS NULL
                  AND last_crawled_at < now() - interval '30 days'))
           ORDER BY last_crawled_at NULLS FIRST, id LIMIT %s""", (DISCOVER_PER_RUN,)).fetchall()
    for sid, code, site in todo:
        try:
            if not client.allowed(site):
                conn.execute("UPDATE t85.schools SET crawl_allowed = false, last_crawled_at = now() WHERE id = %s",
                             (sid,))
                continue
            resp = client.get(site)
            p = schools.discover(resp.text, str(resp.url), code)
            conn.execute(
                """UPDATE t85.schools SET crawl_allowed = true, albo_url = %s, trasparenza_url = %s,
                       portal_vendor = %s, last_crawled_at = now() WHERE id = %s""",
                (p.albo_url, p.trasparenza_url, p.vendor, sid))
        except AccessError as exc:
            conn.execute("UPDATE t85.schools SET crawl_allowed = false, last_crawled_at = now() WHERE id = %s", (sid,))
            run.error(f"{code}: {type(exc).__name__}")
        except Exception as exc:
            conn.execute("UPDATE t85.schools SET last_crawled_at = now() WHERE id = %s", (sid,))
            run.error(f"{code}: {type(exc).__name__}: {str(exc)[:200]}")

    rows = conn.execute(
        """SELECT mechanographic_code, name, fiscal_code, region::text, province, municipality, albo_url,
                  trasparenza_url FROM t85.schools
           WHERE crawl_allowed AND (albo_url IS NOT NULL OR trasparenza_url IS NOT NULL)
           ORDER BY (province = 'UD') DESC, last_crawled_at NULLS FIRST LIMIT %s""", (SCHOOLS_PER_RUN,)).fetchall()
    cols = ["mechanographic_code", "name", "fiscal_code", "region", "province", "municipality", "albo_url",
            "trasparenza_url"]
    writer = DatabaseWriter(conn)
    for r in rows:
        school = dict(zip(cols, r))
        try:
            for cand in schools.crawl_school(client, school):
                res = writer.submit(cand, run.id)
                run.count(res.action)
                if res.action == "invalid":
                    run.error(f"{school['mechanographic_code']}: {res.detail}")
            conn.execute("UPDATE t85.schools SET last_crawled_at = now() WHERE mechanographic_code = %s",
                         (school["mechanographic_code"],))
        except AccessError as exc:
            conn.execute("UPDATE t85.schools SET crawl_allowed = false WHERE mechanographic_code = %s",
                         (school["mechanographic_code"],))
            run.error(f"{school['mechanographic_code']}: {type(exc).__name__}")
        except Exception as exc:
            run.error(f"{school['mechanographic_code']}: {type(exc).__name__}: {str(exc)[:200]}")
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
        local = deadline.astimezone().strftime("%d/%m/%Y %H:%M")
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


JOBS: dict[str, JobFn] = {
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
