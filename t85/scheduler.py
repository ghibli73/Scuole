"""A0 Master Orchestrator: scheduler persistente su PostgreSQL.

- Lo stato (prossima esecuzione, errori consecutivi, sospensioni) vive in t85.scheduled_jobs:
  un riavvio del worker o del PC riprende da li.
- Un advisory lock per lavoro impedisce esecuzioni doppie anche con piu worker.
- Dopo un'interruzione, un'esecuzione mancata viene recuperata una sola volta.
- Errori di accesso (robots, login, CAPTCHA) sospendono subito il lavoro e avvisano l'amministratore.
- Altri errori: nuovo tentativo alla prossima esecuzione; dopo N fallimenti consecutivi sospensione e allerta.
"""
from __future__ import annotations

import logging
import signal
import time
import zlib
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import psycopg
import yaml
from psycopg.types.json import Jsonb

from t85.alerts import raise_alert
from t85.connectors.common import CONFIG, load_yaml
from t85.cron import Cron
from t85.http import AccessError, SourceUnreachable
from t85.jobs import JOBS
from t85.runs import monitoring_run

log = logging.getLogger("t85.scheduler")


def _agent_cfg(code: str) -> dict:
    path = next((CONFIG / "agents").glob(f"{code}_*.yaml"))
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def next_fire(cron: Cron, after_utc: datetime, tz: ZoneInfo) -> datetime:
    local = after_utc.astimezone(tz).replace(tzinfo=None)
    return cron.next_after(local).replace(tzinfo=tz).astimezone(timezone.utc)


class Scheduler:
    def __init__(self, dsn: str, *, now=lambda: datetime.now(timezone.utc), jobs=None):
        self.dsn = dsn
        self.now = now
        self.jobs = jobs or JOBS
        cfg = load_yaml("schedule.yaml")
        self.tz = ZoneInfo(cfg.get("timezone", "Europe/Rome"))
        self.defs = {j["name"]: j for j in cfg["jobs"]}
        self._stop = False

    def connect(self) -> psycopg.Connection:
        conn = psycopg.connect(self.dsn, autocommit=True)
        conn.execute("SET search_path = t85, public")
        return conn

    def sync(self, conn: psycopg.Connection) -> None:
        """Allinea t85.scheduled_jobs alla configurazione (nuovi lavori, cron cambiati)."""
        for name, d in self.defs.items():
            if name not in self.jobs:
                raise KeyError(f"lavoro senza implementazione: {name}")
            nf = next_fire(Cron(d["cron"]), self.now(), self.tz)
            conn.execute(
                """INSERT INTO scheduled_jobs (name, agent_code, cron, next_fire_at) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (name) DO UPDATE SET agent_code = EXCLUDED.agent_code, cron = EXCLUDED.cron,
                       next_fire_at = CASE WHEN scheduled_jobs.cron <> EXCLUDED.cron THEN EXCLUDED.next_fire_at
                                           ELSE scheduled_jobs.next_fire_at END,
                       updated_at = now()""",
                (name, d["agent"], d["cron"], nf))

    def due(self, conn) -> list[str]:
        return [r[0] for r in conn.execute(
            "SELECT name FROM scheduled_jobs WHERE NOT suspended AND next_fire_at <= %s ORDER BY next_fire_at",
            (self.now(),)).fetchall() if r[0] in self.defs]

    def run_job(self, conn, name: str, *, manual: bool = False) -> str:
        d = self.defs[name]
        lock = zlib.crc32(name.encode())
        if not conn.execute("SELECT pg_try_advisory_lock(%s)", (lock,)).fetchone()[0]:
            return "locked"
        try:
            row = conn.execute("SELECT state, consecutive_failures FROM scheduled_jobs WHERE name = %s",
                               (name,)).fetchone()
            state, failures = (row[0] or {}), row[1]
            fired = self.now()
            if not manual:
                # La prossima esecuzione si calcola da adesso: le esecuzioni mancate si recuperano una volta sola.
                conn.execute("UPDATE scheduled_jobs SET last_fire_at = %s, next_fire_at = %s WHERE name = %s",
                             (fired, next_fire(Cron(d["cron"]), fired, self.tz), name))
            status, new_state = "success", state
            try:
                with monitoring_run(conn, d["agent"], name, d.get("source")) as run:
                    new_state = {**state, **(self.jobs[name](conn, run, state) or {})}
                    if run.errors:
                        status = "partial"
            except SourceUnreachable as exc:
                # anomalia semplice: rete o sito momentaneamente giu, si riprova alla prossima esecuzione
                status = "failed"
                failures += 1
                if failures >= _agent_cfg(d["agent"])["error_handling"]["escalate_after_failures"]:
                    raise_alert(conn, "fonte_non_raggiungibile", "warning",
                                f"La fonte del lavoro {name} non e raggiungibile da {failures} esecuzioni: {exc}",
                                f"unreachable:{name}:{self.now():%Y%m%d}", source_code=d.get("source"))
            except AccessError as exc:
                # robots negato, login o CAPTCHA: mai aggirare, sospendere e avvisare
                status = "failed"
                failures += 1
                self._suspend(conn, name, d, f"{type(exc).__name__}: {exc}")
            except Exception as exc:  # noqa: BLE001 – registrato in monitoring_runs
                status = "failed"
                log.exception("lavoro %s fallito", name)
                failures += 1
                limit = _agent_cfg(d["agent"])["error_handling"]["escalate_after_failures"]
                if failures >= limit:
                    self._suspend(conn, name, d, f"{failures} fallimenti consecutivi: {type(exc).__name__}: {exc}")
            if status != "failed":
                failures = 0
            conn.execute(
                """UPDATE scheduled_jobs SET last_status = %s, last_finished_at = now(),
                       consecutive_failures = %s, state = %s, updated_at = now() WHERE name = %s""",
                (status, failures, Jsonb(new_state), name))
            return status
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (lock,))

    def _suspend(self, conn, name, d, reason: str) -> None:
        conn.execute("UPDATE scheduled_jobs SET suspended = true, suspended_reason = %s WHERE name = %s",
                     (reason[:2000], name))
        raise_alert(conn, "anomalia_admin", "critical",
                    f"Lavoro {name} sospeso: {reason}. Riattivare con: t85 jobs resume {name}",
                    f"suspended:{name}:{self.now():%Y%m%d%H%M}", source_code=d.get("source"))

    def tick(self) -> list[tuple[str, str]]:
        done = []
        with self.connect() as conn:
            for name in self.due(conn):
                done.append((name, self.run_job(conn, name)))
        return done

    @staticmethod
    def close_orphans(conn) -> list[str]:
        """Esecuzioni rimaste "running" da un arresto (Docker chiuso, PC spento): se nessuno tiene il lucchetto
        del lavoro, nessuno le sta eseguendo, e si chiudono come interrotte."""
        closed = []
        for (name,) in conn.execute("SELECT DISTINCT job_name FROM t85.monitoring_runs WHERE status = 'running'"
                                    ).fetchall():
            lock = zlib.crc32(name.encode())
            if conn.execute("SELECT pg_try_advisory_lock(%s)", (lock,)).fetchone()[0]:
                conn.execute("""UPDATE t85.monitoring_runs SET status = 'failed', finished_at = now(),
                                    log = log || '[{"msg":"interrotto, chiuso all avvio dello scheduler"}]'::jsonb
                                WHERE job_name = %s AND status = 'running'""", (name,))
                conn.execute("SELECT pg_advisory_unlock(%s)", (lock,))
                log.info("esecuzione interrotta chiusa: %s", name)
                closed.append(name)
        return closed

    def loop(self, interval: float = 30.0) -> None:
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "_stop", True))
        with self.connect() as conn:
            self.sync(conn)
            self.close_orphans(conn)
        log.info("scheduler avviato con %d lavori", len(self.defs))
        while not self._stop:
            try:
                for name, status in self.tick():
                    log.info("lavoro %s: %s", name, status)
            except psycopg.OperationalError:
                log.exception("database non raggiungibile, nuovo tentativo tra %ss", interval)
            for _ in range(int(interval)):
                if self._stop:
                    break
                time.sleep(1)
        log.info("scheduler fermato")
