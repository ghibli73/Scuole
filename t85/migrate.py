"""Applica in ordine le migrazioni SQL di db/migrations non ancora registrate.

Uso: python -m t85.migrate  (legge la connessione da T85_DATABASE_URL)
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import psycopg

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "db" / "migrations"


def applied_versions(conn: psycopg.Connection) -> set[str]:
    exists = conn.execute("SELECT to_regclass('t85.schema_migrations')").fetchone()[0]
    if exists is None:
        return set()
    return {r[0] for r in conn.execute("SELECT version FROM t85.schema_migrations")}


def migrate(dsn: str) -> list[str]:
    done: list[str] = []
    with psycopg.connect(dsn, autocommit=True) as conn:
        already = applied_versions(conn)
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            version = path.stem
            if version in already:
                continue
            conn.execute(path.read_text(encoding="utf-8"))
            done.append(version)
    return done


def main() -> int:
    dsn = os.environ.get("T85_DATABASE_URL")
    if not dsn:
        print("T85_DATABASE_URL non impostata", file=sys.stderr)
        return 2
    for v in migrate(dsn):
        print(f"applicata {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
