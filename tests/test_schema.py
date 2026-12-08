"""Test di integrita' dello schema PostgreSQL (FASE 2)."""
import hashlib
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

NOW = datetime.now(timezone.utc)


def fp(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def make_authority(conn, cf="83006860155", name="IIS ETTORE MAJORANA"):
    return conn.execute(
        "INSERT INTO authorities (fiscal_code, name, is_school, region) VALUES (%s, %s, true, 'LOM') RETURNING id",
        (cf, name),
    ).fetchone()[0]


def source_id(conn, code="anac_pvl"):
    return conn.execute("SELECT id FROM sources WHERE code = %s", (code,)).fetchone()[0]


def make_tender(conn, key="t1", status="da_verificare", deadline=NOW + timedelta(days=20),
                verified=False, relevant=True, authority=None):
    authority = authority or make_authority(conn, cf=None, name=f"Scuola {key}")
    return conn.execute(
        """INSERT INTO tenders (fingerprint, title, authority_id, notice_type, status, published_at,
               deadline_at, deadline_verified, is_relevant, primary_source_id, primary_source_url,
               last_verified_at, cpv_codes, region)
           VALUES (%s, %s, %s, 'bando', %s, %s, %s, %s, %s, %s, %s, now(), %s, 'LOM') RETURNING id""",
        (fp(key), f"Viaggi di istruzione {key}", authority, status, NOW - timedelta(days=1),
         deadline, verified, relevant, source_id(conn), "https://pubblicitalegale.anticorruzione.it/x",
         ["63516000"]),
    ).fetchone()[0]


def test_all_required_tables_exist(conn):
    required = {"tenders", "schools", "authorities", "documents", "sources", "tender_events",
                "classifications", "monitoring_runs", "alerts"}
    rows = conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 't85'").fetchall()
    assert required <= {r[0] for r in rows}


def test_sources_seeded_and_noncompliant_disabled(conn):
    rows = dict(conn.execute("SELECT code, enabled FROM sources").fetchall())
    assert rows["anac_pvl"] and rows["ted"] and rows["school_portals"] and not rows["sintel"]
    assert not rows["mepa_vetrina"] and not rows["apptel_veneto"] and not rows["eappalti_fvg"]


def test_cannot_enable_source_denied_by_robots(conn):
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE sources SET enabled = true WHERE code = 'apptel_veneto'")


def test_tender_requires_source_and_verification_date(conn):
    a = make_authority(conn)
    with pytest.raises(psycopg.errors.NotNullViolation):
        conn.execute(
            """INSERT INTO tenders (fingerprint, title, authority_id, notice_type, primary_source_id,
                   primary_source_url) VALUES (%s, 'x', %s, 'bando', %s, 'https://a')""",
            (fp("nv"), a, source_id(conn)))


def test_open_status_requires_verified_deadline(conn):
    with pytest.raises(psycopg.errors.CheckViolation):
        make_tender(conn, key="open-unverified", status="aperta", verified=False)


def test_open_tender_with_verified_deadline_is_operational(conn):
    tid = make_tender(conn, key="op", status="aperta", verified=True)
    ids = [r[0] for r in conn.execute("SELECT id FROM v_operational_tenders").fetchall()]
    assert tid in ids


def test_operational_view_excludes_unverified_irrelevant_and_closed(conn):
    t1 = make_tender(conn, key="dv")
    t2 = make_tender(conn, key="irr", status="aperta", verified=True, relevant=False)
    t3 = make_tender(conn, key="agg", status="aggiudicata")
    ids = {r[0] for r in conn.execute("SELECT id FROM v_operational_tenders").fetchall()}
    assert not ids & {t1, t2, t3}


def test_duplicate_fingerprint_rejected(conn):
    make_tender(conn, key="dup")
    with pytest.raises(psycopg.errors.UniqueViolation):
        make_tender(conn, key="dup")


def test_duplicate_cig_across_tenders_rejected(conn):
    t1 = make_tender(conn, key="c1")
    t2 = make_tender(conn, key="c2")
    conn.execute("INSERT INTO tender_lots (tender_id, lot_number, cig) VALUES (%s, '1', 'BE253BA1A2')", (t1,))
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO tender_lots (tender_id, lot_number, cig) VALUES (%s, '1', 'BE253BA1A2')", (t2,))


def test_invalid_cig_and_cpv_rejected(conn):
    t = make_tender(conn, key="bad")
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO tender_lots (tender_id, lot_number, cig) VALUES (%s, '1', 'abc')", (t,))


def test_invalid_cpv_array_rejected(conn):
    t = make_tender(conn, key="cpvbad")
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE tenders SET cpv_codes = ARRAY['6351'] WHERE id = %s", (t,))


def test_version_increments_on_update(conn):
    t = make_tender(conn, key="ver")
    conn.execute("UPDATE tenders SET title = 'nuovo titolo' WHERE id = %s", (t,))
    assert conn.execute("SELECT version FROM tenders WHERE id = %s", (t,)).fetchone()[0] == 2


def test_tender_events_are_append_only(conn):
    t = make_tender(conn, key="ev")
    eid = conn.execute(
        "INSERT INTO tender_events (tender_id, event_type) VALUES (%s, 'created') RETURNING id", (t,)
    ).fetchone()[0]
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("UPDATE tender_events SET note = 'x' WHERE id = %s", (eid,))


def test_score_components_bounded_and_total_computed(conn):
    t = make_tender(conn, key="sc")
    total = conn.execute(
        """INSERT INTO classifications (tender_id, version, classifier, ruleset_version, category,
               is_relevant, confidence, score_relevance, score_value, score_t85_fit, score_time,
               score_completeness, score_proximity)
           VALUES (%s, 1, 'rules', 'test', 'viaggio_istruzione', true, 0.9, 30, 16, 12, 15, 8, 3)
           RETURNING score_total""", (t,)).fetchone()[0]
    assert total == 84
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            """INSERT INTO classifications (tender_id, version, classifier, ruleset_version, category,
                   is_relevant, confidence, score_relevance, score_value, score_t85_fit, score_time,
                   score_completeness, score_proximity)
               VALUES (%s, 2, 'rules', 'test', 'viaggio_istruzione', true, 0.9, 31, 0, 0, 0, 0, 0)""", (t,))


def test_expire_past_deadlines_marks_and_logs(conn):
    t = make_tender(conn, key="exp", deadline=NOW + timedelta(hours=1))
    n = conn.execute("SELECT expire_past_deadlines(%s)", (NOW + timedelta(hours=2),)).fetchone()[0]
    assert n >= 1
    assert conn.execute("SELECT status FROM tenders WHERE id = %s", (t,)).fetchone()[0] == "scaduta"
    assert conn.execute(
        "SELECT count(*) FROM tender_events WHERE tender_id = %s AND event_type = 'status_changed'", (t,)
    ).fetchone()[0] == 1


def test_archive_keeps_identifiers_and_blocks_reinsertion(conn):
    t = make_tender(conn, key="arc", status="aggiudicata")
    conn.execute("INSERT INTO tender_identifiers VALUES (%s, 'CIG', 'BE253BB275')", (t,))
    conn.execute("UPDATE tenders SET updated_at = now() - interval '40 days' WHERE id = %s", (t,))
    # il trigger di versione riporta updated_at a now(): forziamo con session_replication_role
    conn.execute("SET session_replication_role = replica")
    conn.execute("UPDATE tenders SET updated_at = now() - interval '40 days' WHERE id = %s", (t,))
    conn.execute("SET session_replication_role = origin")
    assert conn.execute("SELECT archive_closed_tenders()").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM tenders WHERE id = %s", (t,)).fetchone()[0] == 0
    keys = {r[0] for r in conn.execute("SELECT scheme FROM closed_tender_keys").fetchall()}
    assert {"CIG", "FINGERPRINT"} <= keys
    t2 = make_tender(conn, key="arc-again")
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO tender_identifiers VALUES (%s, 'CIG', 'BE253BB275')", (t2,))


def test_expiring_72h_view(conn):
    soon = make_tender(conn, key="soon", status="aperta", verified=True, deadline=NOW + timedelta(hours=30))
    later = make_tender(conn, key="later", status="aperta", verified=True, deadline=NOW + timedelta(days=10))
    ids = {r[0] for r in conn.execute("SELECT id FROM v_expiring_72h").fetchall()}
    assert soon in ids and later not in ids


def test_run_status_consistency(conn):
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("INSERT INTO monitoring_runs (agent_code, job_name, status) VALUES ('A1', 'x', 'success')")


def test_writer_role_cannot_update_events(conn):
    priv = conn.execute(
        "SELECT has_table_privilege('t85_writer', 't85.tender_events', 'UPDATE')").fetchone()[0]
    assert priv is False
    assert conn.execute(
        "SELECT has_table_privilege('t85_reader', 't85.tenders', 'INSERT')").fetchone()[0] is False
