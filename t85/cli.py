"""Riga di comando T85.

  python -m t85.cli migrate
  python -m t85.cli load-mim [--year 202627 --snapshot 20260901] [--file percorso.csv]
  python -m t85.cli discover-schools [--limit N] [--province UD]
  python -m t85.cli run pvl|ted|schools [--dry-run] [--limit N]
  python -m t85.cli probe            # prova dal vivo di tutte le fonti, senza scrivere nel database
  python -m t85.cli backup DIR
  python -m t85.cli worker           # scheduler permanente (A0)
  python -m t85.cli jobs list|run NOME|resume NOME
  python -m t85.cli alerts           # allerte aperte

La connessione si legge da T85_DATABASE_URL.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import psycopg

from t85 import migrate as migrate_mod
from t85.connectors import mim, pvl, schools, ted
from t85.http import AccessError, PoliteClient
from t85.normalize import norm_text
from t85.runs import monitoring_run
from t85.writer import DatabaseWriter


def _dsn() -> str:
    dsn = os.environ.get("T85_DATABASE_URL")
    if not dsn:
        sys.exit("T85_DATABASE_URL non impostata")
    return dsn


def _connect() -> psycopg.Connection:
    conn = psycopg.connect(_dsn(), autocommit=True)
    conn.execute("SET search_path = t85, public")
    return conn


def cmd_migrate(_args) -> None:
    for v in migrate_mod.migrate(_dsn()):
        print(f"applicata {v}")


def cmd_load_mim(args) -> None:
    conn = _connect()
    for kind in ("statali", "paritarie"):
        if args.file and kind == "paritarie":
            break
        if args.file:
            text = Path(args.file).read_text(encoding="utf-8-sig", errors="replace")
        else:
            url = mim.dataset_url(kind, args.year, args.snapshot)
            client = PoliteClient(min_interval=2, max_bytes=400 * 1024 * 1024, timeout=300)
            text = client.get(url).content.decode("utf-8-sig", errors="replace")
        stats = mim.load(conn, mim.parse(text), state_schools=(kind == "statali"), school_year=args.year)
        print(f"{kind}: righe {stats.rows}, regioni pilota {stats.in_scope}, istituti {stats.institutes}, "
              f"nuovi comuni {stats.municipalities}")


def cmd_discover(args) -> None:
    conn = _connect()
    client = PoliteClient(min_interval=4)
    q = "SELECT id, mechanographic_code, website FROM schools WHERE website IS NOT NULL"
    params: list = []
    if args.province:
        q += " AND province = %s"
        params.append(args.province)
    q += " ORDER BY last_crawled_at NULLS FIRST, id"
    if args.limit:
        q += f" LIMIT {int(args.limit)}"
    found = 0
    for sid, code, site in conn.execute(q, params).fetchall():
        try:
            allowed = client.allowed(site)
            if not allowed:
                conn.execute("UPDATE schools SET crawl_allowed = false, last_crawled_at = now() WHERE id = %s", (sid,))
                print(f"{code}: robots.txt nega l'accesso")
                continue
            resp = client.get(site)
            portals = schools.discover(resp.text, str(resp.url), code)
            conn.execute(
                """UPDATE schools SET crawl_allowed = true, albo_url = %s, trasparenza_url = %s,
                       portal_vendor = %s, last_crawled_at = now() WHERE id = %s""",
                (portals.albo_url, portals.trasparenza_url, portals.vendor, sid))
            found += bool(portals.albo_url)
            print(f"{code}: {portals.vendor} albo={portals.albo_url} trasparenza={portals.trasparenza_url}")
        except AccessError as exc:
            print(f"{code}: accesso non consentito ({type(exc).__name__}) – scuola saltata")
        except Exception as exc:  # una scuola non deve fermare le altre
            print(f"{code}: errore {type(exc).__name__}: {exc}")
    print(f"albi individuati: {found}")


def _school_rows(conn, limit: int | None) -> list[dict]:
    q = ("SELECT mechanographic_code, name, fiscal_code, region::text, province, municipality, albo_url, "
         "trasparenza_url FROM schools WHERE crawl_allowed AND (albo_url IS NOT NULL OR trasparenza_url IS NOT NULL)"
         " ORDER BY province, id")
    if limit:
        q += f" LIMIT {int(limit)}"
    cols = ["mechanographic_code", "name", "fiscal_code", "region", "province", "municipality", "albo_url",
            "trasparenza_url"]
    return [dict(zip(cols, r)) for r in conn.execute(q).fetchall()]


def cmd_run(args) -> None:
    conn = _connect()
    writer = DatabaseWriter(conn)
    agent, job, source = {"pvl": ("A1", "anac_pvl_scan", "anac_pvl"),
                          "ted": ("A2", "ted_scan", "ted"),
                          "schools": ("A4", "schools_crawl", "school_portals")}[args.source]
    muni = {r[0]: r[1] for r in conn.execute("SELECT name_norm, province FROM municipalities").fetchall()}
    with monitoring_run(conn, agent, job, source) as run:
        if args.source == "pvl":
            items = pvl.fetch(PoliteClient(min_interval=2), province_for_municipality=lambda m: muni.get(norm_text(m)))
        elif args.source == "ted":
            items = ted.fetch(PoliteClient(min_interval=1))
        else:
            items = _crawl_schools(conn, args.limit, run)
        for cand in items:
            if args.dry_run:
                print(json.dumps({k: cand.get(k) for k in ("title", "notice_type", "deadline_at", "region",
                                                          "province")}, ensure_ascii=False, default=str))
                run.count("unchanged")
                continue
            res = writer.submit(cand, run.id)
            run.count(res.action)
            if res.action == "invalid":
                run.error(f"{cand.get('external_id')}: {res.detail}")
        print(f"run {run.id}: visti {run.items_seen}, nuovi {run.items_new}, aggiornati {run.items_updated}, "
              f"errori {len(run.errors)}")


def _crawl_schools(conn, limit, run):
    client = PoliteClient(min_interval=4)
    for school in _school_rows(conn, limit):
        try:
            yield from schools.crawl_school(client, school)
        except AccessError as exc:
            conn.execute("UPDATE schools SET crawl_allowed = false WHERE mechanographic_code = %s",
                         (school["mechanographic_code"],))
            run.error(f"{school['mechanographic_code']}: {type(exc).__name__}")
        except Exception as exc:
            run.error(f"{school['mechanographic_code']}: {type(exc).__name__}: {exc}")


def cmd_probe(_args) -> None:
    """Prova dal vivo, senza database: verifica raggiungibilita, robots e struttura delle fonti."""
    results = {}
    client = PoliteClient(min_interval=2)
    try:
        items = list(pvl.fetch(client, lookback_hours=24 * 14, max_pages=3, prefixes=["6351"]))
        results["anac_pvl"] = f"OK – {len(items)} avvisi nelle regioni pilota (ultimi 14 giorni, CPV 6351)"
    except Exception as exc:
        results["anac_pvl"] = f"ERRORE {type(exc).__name__}: {exc}"
    try:
        items = list(ted.fetch(client, lookback_days=60, max_pages=2))
        results["ted"] = f"OK – {len(items)} avvisi nelle regioni pilota (ultimi 60 giorni)"
    except Exception as exc:
        results["ted"] = f"ERRORE {type(exc).__name__}: {exc}"
    try:
        nuvola = schools.nuvola_board_url("BSIS03400L", 1)
        entries = schools.parse_board(PoliteClient(min_interval=4).get(nuvola).text, nuvola)
        results["school_portals (Nuvola)"] = f"OK – {len(entries)} voci lette dall'albo di prova"
    except Exception as exc:
        results["school_portals (Nuvola)"] = f"ERRORE {type(exc).__name__}: {exc}"
    for k, v in results.items():
        print(f"{k:28} {v}")


def cmd_backup(args) -> None:
    Path(args.dir).mkdir(parents=True, exist_ok=True)
    out = Path(args.dir) / f"t85-{datetime.now():%Y%m%d-%H%M%S}.dump"
    subprocess.run(["pg_dump", "--format=custom", f"--file={out}", _dsn()], check=True)
    print(out)


def cmd_worker(args) -> None:
    import logging

    from t85.scheduler import Scheduler

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.migrate:
        for v in migrate_mod.migrate(_dsn()):
            logging.info("migrazione applicata: %s", v)
    Scheduler(_dsn()).loop(interval=args.interval)


def cmd_jobs(args) -> None:
    from t85.scheduler import Scheduler

    sched = Scheduler(_dsn())
    conn = _connect()
    sched.sync(conn)
    if args.action == "list":
        rows = conn.execute(
            """SELECT name, agent_code, cron, next_fire_at AT TIME ZONE 'Europe/Rome', last_status,
                      consecutive_failures, suspended FROM scheduled_jobs ORDER BY next_fire_at""").fetchall()
        for r in rows:
            flag = "SOSPESO" if r[6] else ""
            print(f"{r[0]:22} {r[1]} {r[2]:16} prossima {r[3]:%d/%m %H:%M}  ultimo={r[4] or '-'} "
                  f"errori={r[5]} {flag}")
    elif args.action == "run":
        print(sched.run_job(conn, args.name, manual=True))
    elif args.action == "resume":
        conn.execute("UPDATE scheduled_jobs SET suspended = false, suspended_reason = NULL, "
                     "consecutive_failures = 0 WHERE name = %s", (args.name,))
        print(f"{args.name} riattivato")


def cmd_alerts(_args) -> None:
    conn = _connect()
    rows = conn.execute(
        """SELECT created_at AT TIME ZONE 'Europe/Rome', severity, kind, message FROM alerts
           WHERE acknowledged_at IS NULL ORDER BY created_at DESC LIMIT 50""").fetchall()
    for r in rows:
        print(f"{r[0]:%d/%m %H:%M} {r[1]:8} {r[2]:22} {r[3]}")
    if not rows:
        print("nessuna allerta aperta")


def cmd_tenders(args) -> None:
    """Elenco delle procedure attive con punteggio, stato, scadenza e motivo della classificazione."""
    conn = _connect()
    where = "t.status IN ('da_verificare','aperta','sospesa')" + ("" if args.all else " AND t.is_relevant IS TRUE")
    rows = conn.execute(
        f"""SELECT t.commercial_score, t.status::text, t.deadline_at AT TIME ZONE 'Europe/Rome', t.region::text,
                   t.category::text, t.title, a.name, t.relevance_note
            FROM tenders t JOIN authorities a ON a.id = t.authority_id WHERE {where}
            ORDER BY t.commercial_score DESC NULLS LAST, t.deadline_at LIMIT %s""", (args.limit,)).fetchall()
    for sc, st, dl, reg, cat, title, auth, note in rows:
        dls = f"{dl:%d/%m/%Y %H:%M}" if dl else "scadenza ?"
        print(f"{sc if sc is not None else '-':>3} {st:13} {dls:16} {reg or '-':3} {cat or '-':18} "
              f"{title[:70]} – {auth[:40]}")
        if args.why and note:
            print(f"      {note}")
    if not rows:
        print("nessuna procedura" + ("" if args.all else " pertinente"))


def cmd_dashboard(args) -> None:
    from t85.web import serve

    serve(_dsn(), host=args.host, port=args.port)


def cmd_notify(args) -> None:
    from datetime import datetime, timezone

    from t85.notify import MailConfig, build_message, collect, daily_digest, render, send

    conn = _connect()
    cfg = MailConfig.from_env()
    if args.preview:
        subject, text, _ = render(collect(conn, None), cfg.dashboard_url if cfg else "http://localhost:8085",
                                  datetime.now(timezone.utc))
        print(subject, "\n", text, sep="\n")
        return
    if cfg is None:
        raise SystemExit("Email non configurata: impostare T85_SMTP_USER, T85_SMTP_PASSWORD e T85_MAIL_TO in .env")
    if args.test:
        send(cfg, build_message(cfg, "T85 gare scuole: email di prova",
                                "Se leggi questo messaggio, l'invio automatico funziona.",
                                "<p>Se leggi questo messaggio, l'invio automatico funziona.</p>"))
        print(f"Email di prova inviata a {len(cfg.recipients)} destinatari")
        return
    print(daily_digest(conn, cfg=cfg))


def cmd_quality(_args) -> None:
    from t85.quality import as_text, report

    print(as_text(report(_connect())))


def cmd_full_test(args) -> None:
    """Prova generale: tutte le fonti a pieno regime, tutte le scuole, finestre di ricerca lunghe.
    Rispetta robots.txt e l'intervallo minimo per sito come le esecuzioni normali."""
    import logging
    import time

    from t85 import jobs as jobs_mod
    from t85.quality import as_text, report
    from t85.scheduler import Scheduler

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    jobs_mod.PVL_LOOKBACK_HOURS = jobs_mod.PVL_MAX_LOOKBACK_HOURS      # 60 giorni
    jobs_mod.TED_LOOKBACK_DAYS = jobs_mod.TED_MAX_LOOKBACK_DAYS        # 90 giorni
    jobs_mod.DISCOVER_PER_RUN = jobs_mod.SCHOOLS_PER_RUN = 100_000     # tutte le scuole
    jobs_mod.DOCUMENTS_PER_RUN = 100_000
    jobs_mod.SCHOOLS_WORKERS = args.workers
    sched = Scheduler(_dsn())
    conn = _connect()
    sched.sync(conn)
    steps = ["anac_pvl_scan", "ted_scan", "consip_watch"] + ([] if args.skip_schools else ["schools_crawl"]) + \
        ["documents_analyze", "classify_score", "deadline_check", "expiring_72h_check"]
    for name in steps:
        t0 = time.monotonic()
        print(f"== {name} ...", flush=True)
        result = sched.run_job(conn, name, manual=True)
        row = conn.execute("""SELECT status, items_seen, items_new, error_count FROM monitoring_runs
                              WHERE job_name = %s ORDER BY id DESC LIMIT 1""", (name,)).fetchone()
        print(f"== {name}: {result} {row} in {(time.monotonic() - t0) / 60:.1f} min", flush=True)
    print()
    print(as_text(report(conn)))


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="t85")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate").set_defaults(fn=cmd_migrate)
    m = sub.add_parser("load-mim")
    m.add_argument("--year", default="202627")
    m.add_argument("--snapshot", default="20260901")
    m.add_argument("--file")
    m.set_defaults(fn=cmd_load_mim)
    d = sub.add_parser("discover-schools")
    d.add_argument("--limit", type=int)
    d.add_argument("--province")
    d.set_defaults(fn=cmd_discover)
    r = sub.add_parser("run")
    r.add_argument("source", choices=["pvl", "ted", "schools"])
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--limit", type=int)
    r.set_defaults(fn=cmd_run)
    sub.add_parser("probe").set_defaults(fn=cmd_probe)
    b = sub.add_parser("backup")
    b.add_argument("dir")
    b.set_defaults(fn=cmd_backup)
    w = sub.add_parser("worker")
    w.add_argument("--interval", type=float, default=30)
    w.add_argument("--migrate", action="store_true", help="applica le migrazioni prima di partire")
    w.set_defaults(fn=cmd_worker)
    j = sub.add_parser("jobs")
    j.add_argument("action", choices=["list", "run", "resume"])
    j.add_argument("name", nargs="?")
    j.set_defaults(fn=cmd_jobs)
    sub.add_parser("alerts").set_defaults(fn=cmd_alerts)
    tl = sub.add_parser("tenders", help="procedure attive per punteggio")
    tl.add_argument("--all", action="store_true", help="anche quelle non pertinenti")
    tl.add_argument("--why", action="store_true", help="mostra il motivo della classificazione")
    tl.add_argument("--limit", type=int, default=100)
    tl.set_defaults(fn=cmd_tenders)
    db_ = sub.add_parser("dashboard", help="dashboard web locale")
    db_.add_argument("--host", default="127.0.0.1")
    db_.add_argument("--port", type=int, default=8085)
    db_.set_defaults(fn=cmd_dashboard)
    nt = sub.add_parser("notify", help="email giornaliera")
    nt.add_argument("--test", action="store_true", help="invia solo un'email di prova")
    nt.add_argument("--preview", action="store_true", help="mostra il riepilogo senza inviarlo")
    nt.set_defaults(fn=cmd_notify)
    ft = sub.add_parser("prova-generale", help="tutte le fonti e tutte le scuole, subito")
    ft.add_argument("--workers", type=int, default=12, help="siti letti in parallelo (mai due sullo stesso sito)")
    ft.add_argument("--skip-schools", action="store_true")
    ft.set_defaults(fn=cmd_full_test)
    sub.add_parser("quality", help="rapporto di qualita (fonti, scuole, documenti, lavori)").set_defaults(fn=cmd_quality)
    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
