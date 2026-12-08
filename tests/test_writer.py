"""Test del Database Writer, del caricamento MIM e dei run (PostgreSQL reale)."""
import json
from pathlib import Path

import psycopg
import pytest

from t85.connectors import mim, pvl
from t85.runs import monitoring_run
from t85.writer import DatabaseWriter

FIX = Path(__file__).parent / "fixtures"
PVL = json.loads((FIX / "pvl_page.json").read_text())["content"]


@pytest.fixture()
def aconn(db_dsn):
    """Connessione in autocommit su un database pulito per ogni test."""
    with psycopg.connect(db_dsn, autocommit=True) as c:
        c.execute("SET search_path = t85, public")
        yield c
        c.execute("TRUNCATE tenders, authorities, schools, municipalities, closed_tender_keys, monitoring_runs,"
                  " alerts CASCADE")


def cand(i, **over):
    c = pvl.parse_item(PVL[i], "https://pubblicitalegale.anticorruzione.it/api/v0/x")
    c.update(over)
    return c


def test_create_then_unchanged(aconn):
    w = DatabaseWriter(aconn)
    r1 = w.submit(cand(0, region="LOM", province="MB"))
    assert r1.action == "created"
    r2 = w.submit(cand(0, region="LOM", province="MB"))
    assert (r2.action, r2.tender_id) == ("unchanged", r1.tender_id)
    row = aconn.execute("SELECT status, deadline_verified, participation, estimated_value, region "
                        "FROM tenders WHERE id = %s", (r1.tender_id,)).fetchone()
    assert row == ("da_verificare", True, "mepa", 26550, "LOM")
    assert aconn.execute("SELECT count(*) FROM tender_lots").fetchone()[0] == 2
    assert aconn.execute("SELECT count(*) FROM tender_events WHERE event_type='created'").fetchone()[0] == 1


def test_deadline_change_is_logged(aconn):
    w = DatabaseWriter(aconn)
    t = w.submit(cand(0)).tender_id
    r = w.submit(cand(0, deadline_at="2027-01-11T23:59:00+00:00"))
    assert r.action == "updated" and r.tender_id == t
    ev = aconn.execute("SELECT event_type, old_values, new_values FROM tender_events "
                       "WHERE tender_id = %s ORDER BY id DESC LIMIT 1", (t,)).fetchone()
    assert ev[0] == "deadline_changed"
    assert ev[1]["deadline_at"].startswith("2027-01-04") and ev[2]["deadline_at"].startswith("2027-01-11")


def test_same_tender_from_other_source_is_deduplicated_by_cig(aconn):
    w = DatabaseWriter(aconn)
    t = w.submit(cand(0)).tender_id
    other = cand(0, external_id="altro-id", title="Titolo diverso")
    assert w.submit(other).tender_id == t


def test_esito_closes_known_tender(aconn):
    w = DatabaseWriter(aconn)
    t = w.submit(cand(0)).tender_id
    esito = cand(2, lots=[{"lot_number": "1", "cig": "BE0D9BB2FA"}])
    r = w.submit(esito)
    assert (r.action, r.tender_id) == ("closed", t)
    assert aconn.execute("SELECT status FROM tenders WHERE id = %s", (t,)).fetchone()[0] == "aggiudicata"


def test_esito_of_unknown_tender_prevents_future_insertion(aconn):
    w = DatabaseWriter(aconn)
    assert w.submit(cand(2)).action == "closed_keys_recorded"
    late_bando = cand(0, lots=[{"lot_number": "1", "cig": "BZ00000001"}])
    assert w.submit(late_bando).action == "rejected_closed"
    assert aconn.execute("SELECT count(*) FROM tenders").fetchone()[0] == 0


def test_invalid_candidate_and_disabled_source(aconn):
    w = DatabaseWriter(aconn)
    assert w.submit({"title": "x"}).action == "invalid"
    assert w.submit(cand(0, source_code="sintel")).action == "invalid"
    assert w.submit(cand(0, source_url="http://insicuro")).action == "invalid"


def test_school_link_via_mechanographic_code(aconn):
    rows = mim.parse((FIX / "mim_sample.csv").read_text())
    stats = mim.load(aconn, rows, state_schools=True, school_year="202627")
    assert (stats.in_scope, stats.institutes) == (3, 2)
    assert aconn.execute("SELECT province, region::text FROM municipalities WHERE name_norm = 'cesano maderno'"
                         ).fetchone() == ("MB", "LOM")
    site = aconn.execute("SELECT website FROM schools WHERE mechanographic_code = 'UDIC000001'").fetchone()[0]
    assert site == "https://www.scuola-prova.edu.it"
    w = DatabaseWriter(aconn)
    c = {
        "source_code": "school_portals", "external_id": "e" * 64,
        "source_url": "https://nuvola.madisoft.it/bacheca-digitale/7001/documento/UDIC000001",
        "fetched_at": "2026-12-08T00:00:00+00:00", "raw_sha256": "a" * 64,
        "title": "Avviso di indagine di mercato viaggio di istruzione a Vienna", "notice_type": "indagine_mercato",
        "authority": {"name": "IC DI PROVA UDINE", "mechanographic_code": "UDIC000001"},
        "documents": [{"url": "https://nuvola.madisoft.it/file/api/public-file-preview/UDIC000001/x", "kind": "pdf"}],
    }
    r = w.submit(c)
    assert r.action == "created"
    assert aconn.execute("SELECT t.region::text, t.province, s.mechanographic_code FROM tenders t "
                         "JOIN schools s ON s.id = t.school_id WHERE t.id = %s", (r.tender_id,)
                         ).fetchone() == ("FVG", "UD", "UDIC000001")
    assert aconn.execute("SELECT kind FROM documents").fetchone()[0] == "altro"


def test_monitoring_run_records_and_recovers(aconn):
    with monitoring_run(aconn, "A1", "anac_pvl_scan", "anac_pvl") as run:
        run.count("created")
        run.save_cursor({"prefix": "6351", "page": 3})
    row = aconn.execute("SELECT status, items_new, cursor FROM monitoring_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert row == ("success", 1, None)

    with pytest.raises(RuntimeError):
        with monitoring_run(aconn, "A1", "anac_pvl_scan", "anac_pvl") as run:
            run.save_cursor({"prefix": "6351", "page": 7})
            raise RuntimeError("rete caduta")
    # simulazione di un processo interrotto bruscamente
    aconn.execute("UPDATE monitoring_runs SET status='running', finished_at=NULL WHERE id = "
                  "(SELECT max(id) FROM monitoring_runs)")
    with monitoring_run(aconn, "A1", "anac_pvl_scan", "anac_pvl") as run:
        resumed = aconn.execute("SELECT cursor FROM monitoring_runs WHERE id = %s", (run.id,)).fetchone()[0]
    assert resumed == {"prefix": "6351", "page": 7}
    statuses = [r[0] for r in aconn.execute("SELECT status FROM monitoring_runs ORDER BY id").fetchall()]
    assert statuses == ["success", "failed", "success"]
