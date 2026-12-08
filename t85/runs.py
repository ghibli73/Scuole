"""Registrazione delle esecuzioni dei job in monitoring_runs, con cursore di ripresa."""
from __future__ import annotations

import traceback
from contextlib import contextmanager
from dataclasses import dataclass, field

from psycopg import Connection
from psycopg.types.json import Jsonb


@dataclass
class Run:
    conn: Connection
    id: int
    job_name: str
    items_seen: int = 0
    items_new: int = 0
    items_updated: int = 0
    errors: list[str] = field(default_factory=list)
    log: list[dict] = field(default_factory=list)

    def count(self, action: str) -> None:
        self.items_seen += 1
        if action == "created":
            self.items_new += 1
        elif action in ("updated", "closed"):
            self.items_updated += 1

    def error(self, message: str) -> None:
        self.errors.append(message[:2000])

    def save_cursor(self, cursor: dict) -> None:
        """Salva subito il punto di ripresa (sopravvive a un'interruzione)."""
        with self.conn.transaction():
            self.conn.execute("UPDATE t85.monitoring_runs SET cursor = %s WHERE id = %s", (Jsonb(cursor), self.id))


def last_cursor(conn: Connection, job_name: str) -> dict | None:
    """Cursore dell'ultimo run interrotto o fallito dello stesso job, se esiste."""
    row = conn.execute(
        "SELECT cursor, status FROM t85.monitoring_runs WHERE job_name = %s ORDER BY started_at DESC, id DESC LIMIT 1",
        (job_name,)).fetchone()
    if row and row[1] in ("running", "failed", "partial") and row[0]:
        return row[0]
    return None


@contextmanager
def monitoring_run(conn: Connection, agent_code: str, job_name: str, source_code: str | None = None):
    with conn.transaction():
        # Un run rimasto "running" da un'interruzione precedente viene chiuso come fallito.
        conn.execute(
            "UPDATE t85.monitoring_runs SET status = 'failed', finished_at = now(),"
            " log = log || '[{\"msg\":\"interrotto, chiuso al riavvio\"}]'::jsonb"
            " WHERE job_name = %s AND status = 'running'", (job_name,))
        src = None
        if source_code:
            r = conn.execute("SELECT id FROM t85.sources WHERE code = %s", (source_code,)).fetchone()
            src = r[0] if r else None
        prev = last_cursor(conn, job_name)
        run_id = conn.execute(
            "INSERT INTO t85.monitoring_runs (agent_code, source_id, job_name, cursor) VALUES (%s, %s, %s, %s)"
            " RETURNING id", (agent_code, src, job_name, Jsonb(prev) if prev else None)).fetchone()[0]
    run = Run(conn, run_id, job_name)
    status = "success"
    try:
        yield run
        if run.errors:
            status = "partial"
    except Exception as exc:  # registrato e rilanciato
        status = "failed"
        run.error(f"{type(exc).__name__}: {exc}")
        run.log.append({"traceback": traceback.format_exc()[-4000:]})
        raise
    finally:
        with conn.transaction():
            conn.execute(
                """UPDATE t85.monitoring_runs SET status = %s, finished_at = now(), items_seen = %s,
                       items_new = %s, items_updated = %s, error_count = %s, log = log || %s,
                       cursor = CASE WHEN %s = 'success' THEN NULL ELSE cursor END
                   WHERE id = %s""",
                (status, run.items_seen, run.items_new, run.items_updated, len(run.errors),
                 Jsonb(run.log + [{"error": e} for e in run.errors]), status, run.id))
