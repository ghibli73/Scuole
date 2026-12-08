"""Allerte e anomalie (tabella t85.alerts), con deduplica per chiave."""
from __future__ import annotations

from psycopg import Connection


def raise_alert(conn: Connection, kind: str, severity: str, message: str, dedup_key: str, *,
                tender_id=None, source_code: str | None = None, run_id: int | None = None) -> bool:
    """Registra un'allerta. Restituisce False se la stessa allerta esiste gia."""
    src = None
    if source_code:
        row = conn.execute("SELECT id FROM t85.sources WHERE code = %s", (source_code,)).fetchone()
        src = row[0] if row else None
    cur = conn.execute(
        """INSERT INTO t85.alerts (kind, severity, tender_id, source_id, run_id, message, dedup_key)
           VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (dedup_key) DO NOTHING""",
        (kind, severity, tender_id, src, run_id, message[:4000], dedup_key))
    return cur.rowcount == 1
