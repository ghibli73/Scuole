import os
import uuid

import psycopg
import pytest

from t85.migrate import migrate

ADMIN_DSN = os.environ.get("T85_TEST_ADMIN_DSN", "postgresql://postgres@localhost:5432/postgres")


@pytest.fixture(scope="session")
def db_dsn():
    """Crea un database temporaneo, applica le migrazioni, lo elimina a fine sessione."""
    name = f"t85_test_{uuid.uuid4().hex[:8]}"
    try:
        admin = psycopg.connect(ADMIN_DSN, autocommit=True)
    except psycopg.OperationalError as exc:  # pragma: no cover
        if "T85_TEST_ADMIN_DSN" in os.environ:
            pytest.fail(f"PostgreSQL non raggiungibile: {exc}")
        pytest.skip(f"PostgreSQL non raggiungibile: {exc}")
    admin.execute(f'CREATE DATABASE "{name}"')
    dsn = psycopg.conninfo.make_conninfo(ADMIN_DSN, dbname=name)
    migrate(dsn)
    yield dsn
    admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
    admin.close()


@pytest.fixture()
def conn(db_dsn):
    """Connessione con transazione annullata a fine test."""
    with psycopg.connect(db_dsn) as c:
        c.execute("SET search_path = t85, public")
        yield c
        c.rollback()
