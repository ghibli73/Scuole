"""Test di cron, scheduler persistente (A0) e lavori A8 / backup."""
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import psycopg
import pytest

from t85 import jobs as jobs_mod
from t85.cron import Cron
from t85.http import RobotsDenied, SourceUnreachable
from t85.scheduler import Scheduler, next_fire

ROME = ZoneInfo("Europe/Rome")


# -- cron -----------------------------------------------------------------------

def test_cron_every_four_hours():
    c = Cron("15 */4 * * *")
    assert c.next_after(datetime(2026, 12, 8, 9, 0)) == datetime(2026, 12, 8, 12, 15)
    assert c.next_after(datetime(2026, 12, 8, 20, 15)) == datetime(2026, 12, 9, 0, 15)


def test_cron_month_list_and_day():
    c = Cron("0 4 15 9,10 *")
    assert c.next_after(datetime(2026, 12, 8)) == datetime(2027, 9, 15, 4, 0)


def test_cron_invalid():
    with pytest.raises(ValueError):
        Cron("61 * * * *")
    with pytest.raises(ValueError):
        Cron("* * *")


def test_next_fire_uses_rome_time():
    nf = next_fire(Cron("0 2 * * *"), datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc), ROME)
    assert nf == datetime(2026, 12, 9, 1, 0, tzinfo=timezone.utc)  # 02:00 a Roma = 01:00 UTC in inverno


def test_every_configured_job_has_an_implementation():
    s = Scheduler("postgresql://unused")
    assert set(s.defs) <= set(jobs_mod.JOBS)


# -- scheduler su database ------------------------------------------------------

@pytest.fixture()
def sched_env(db_dsn):
    clock = {"now": datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)}
    calls = []

    def ok(conn, run, state):
        calls.append("ok")
        run.items_seen += 1
        return {"n": state.get("n", 0) + 1}

    def boom(conn, run, state):
        calls.append("boom")
        raise RuntimeError("errore imprevisto")

    def robots(conn, run, state):
        raise RobotsDenied("https://x/")

    def offline(conn, run, state):
        raise SourceUnreachable("https://x: ConnectError")

    fake = {name: ok for name in jobs_mod.JOBS}
    s = Scheduler(db_dsn, now=lambda: clock["now"], jobs=fake)
    with s.connect() as c:
        c.execute("TRUNCATE scheduled_jobs, alerts, monitoring_runs CASCADE")
        s.sync(c)
    yield s, clock, calls, fake, {"boom": boom, "robots": robots, "offline": offline}
    with s.connect() as c:
        c.execute("TRUNCATE scheduled_jobs, alerts, monitoring_runs CASCADE")


def test_sync_and_due(sched_env):
    s, clock, calls, *_ = sched_env
    with s.connect() as c:
        assert c.execute("SELECT count(*) FROM scheduled_jobs").fetchone()[0] == len(s.defs)
        assert s.due(c) == []
    clock["now"] += timedelta(hours=1)  # 11:00 UTC = 12:00 Roma: scatta expiring_72h_check (:50) e altri
    with s.connect() as c:
        assert "expiring_72h_check" in s.due(c)


def test_run_persists_state_and_reschedules(sched_env):
    s, clock, calls, *_ = sched_env
    clock["now"] += timedelta(days=2)  # worker spento due giorni: un solo recupero per lavoro
    done = s.tick()
    # tutti tranne l'anagrafe MIM, pianificata solo a settembre e ottobre
    assert {n for n, _ in done} == set(s.defs) - {"mim_registry_refresh"}
    assert all(st == "success" for _, st in done)
    assert s.tick() == []
    with s.connect() as c:
        state, nf = c.execute("SELECT state, next_fire_at FROM scheduled_jobs WHERE name='anac_pvl_scan'").fetchone()
        assert state == {"n": 1} and nf > clock["now"]
        assert c.execute("SELECT count(*) FROM monitoring_runs WHERE status='success'").fetchone()[0] == len(done)


def test_repeated_failures_suspend_and_alert(sched_env):
    s, clock, calls, fake, bad = sched_env
    fake["ted_scan"] = bad["boom"]
    with s.connect() as c:
        for _ in range(3):  # A2: escalate_after_failures = 3
            assert s.run_job(c, "ted_scan", manual=True) == "failed"
        susp, fails = c.execute("SELECT suspended, consecutive_failures FROM scheduled_jobs WHERE name='ted_scan'"
                                ).fetchone()
        assert susp and fails == 3
        assert c.execute("SELECT count(*) FROM alerts WHERE kind='anomalia_admin' AND severity='critical'"
                         ).fetchone()[0] == 1
        clock["now"] += timedelta(days=1)
        assert "ted_scan" not in s.due(c)


def test_robots_denied_suspends_immediately(sched_env):
    s, clock, calls, fake, bad = sched_env
    fake["schools_crawl"] = bad["robots"]
    with s.connect() as c:
        assert s.run_job(c, "schools_crawl", manual=True) == "failed"
        assert c.execute("SELECT suspended FROM scheduled_jobs WHERE name='schools_crawl'").fetchone()[0]


def test_unreachable_source_retries_then_alerts(sched_env):
    s, clock, calls, fake, bad = sched_env
    fake["anac_pvl_scan"] = bad["offline"]
    with s.connect() as c:
        s.run_job(c, "anac_pvl_scan", manual=True)
        s.run_job(c, "anac_pvl_scan", manual=True)
        assert c.execute("SELECT count(*) FROM alerts").fetchone()[0] == 0
        s.run_job(c, "anac_pvl_scan", manual=True)
        row = c.execute("SELECT suspended, consecutive_failures FROM scheduled_jobs WHERE name='anac_pvl_scan'"
                        ).fetchone()
        assert row == (False, 3)
        assert c.execute("SELECT kind FROM alerts").fetchone()[0] == "fonte_non_raggiungibile"
        fake["anac_pvl_scan"] = lambda conn, run, state: {}
        s.run_job(c, "anac_pvl_scan", manual=True)
        assert c.execute("SELECT consecutive_failures FROM scheduled_jobs WHERE name='anac_pvl_scan'"
                         ).fetchone()[0] == 0


def test_lock_prevents_double_run(sched_env):
    s, *_ = sched_env
    with s.connect() as other, s.connect() as c:
        import zlib
        other.execute("SELECT pg_advisory_lock(%s)", (zlib.crc32(b"ted_scan"),))
        assert s.run_job(c, "ted_scan", manual=True) == "locked"


# -- lavori A8 e backup -----------------------------------------------------------

def _tender(conn, key, deadline, relevant=True, participation="mepa", verified=True):
    import hashlib
    src = conn.execute("SELECT id FROM sources WHERE code='anac_pvl'").fetchone()[0]
    a = conn.execute("INSERT INTO authorities (name) VALUES (%s) RETURNING id", (f"Scuola {key}",)).fetchone()[0]
    return conn.execute(
        """INSERT INTO tenders (fingerprint, title, authority_id, notice_type, deadline_at, deadline_verified,
               is_relevant, participation, primary_source_id, primary_source_url, last_verified_at)
           VALUES (%s, %s, %s, 'bando', %s, %s, %s, %s, %s, 'https://x', now()) RETURNING id""",
        (hashlib.sha256(key.encode()).hexdigest(), f"Viaggio {key}", a, deadline, verified, relevant,
         participation, src)).fetchone()[0]


class _Run:
    def __init__(self):
        self.id, self.items_seen, self.items_updated, self.log, self.errors = None, 0, 0, [], []


def test_deadline_check_promotes_and_expires(db_dsn):
    now = datetime.now(timezone.utc)
    with psycopg.connect(db_dsn, autocommit=True) as c:
        c.execute("SET search_path = t85, public")
        ok = _tender(c, "ok", now + timedelta(days=10))
        noinfo = _tender(c, "noinfo", now + timedelta(days=10), participation="non_indicata")
        irrelevant = _tender(c, "irr", now + timedelta(days=10), relevant=None)
        past = _tender(c, "past", now - timedelta(hours=1))
        jobs_mod.job_deadline_check(c, _Run(), {})
        st = dict(c.execute("SELECT id, status::text FROM tenders").fetchall())
        assert st[ok] == "aperta" and st[noinfo] == "da_verificare"
        assert st[irrelevant] == "da_verificare" and st[past] == "scaduta"

        soon = _tender(c, "soon", now + timedelta(hours=20))
        jobs_mod.job_deadline_check(c, _Run(), {})
        r = _Run()
        jobs_mod.job_expiring_72h(c, r, {})
        jobs_mod.job_expiring_72h(c, r, {})
        assert c.execute("SELECT count(*) FROM alerts WHERE kind='scadenza_72h' AND tender_id=%s",
                         (soon,)).fetchone()[0] == 1
        c.execute("TRUNCATE tenders, authorities, alerts CASCADE")


def test_backup_rotation(db_dsn, tmp_path, monkeypatch):
    monkeypatch.setattr(jobs_mod, "BACKUP_DIR", tmp_path)
    monkeypatch.setattr(jobs_mod, "BACKUP_KEEP", 2)
    monkeypatch.setenv("T85_DATABASE_URL", db_dsn)
    for i in range(3):
        (tmp_path / f"t85-2026010{i}-000000.dump").write_bytes(b"x")
    with psycopg.connect(db_dsn, autocommit=True) as c:
        r = _Run()
        jobs_mod.job_backup(c, r, {})
    files = sorted(p.name for p in tmp_path.glob("t85-*.dump"))
    assert len(files) == 2 and r.log[0]["size"] > 1000


def test_school_year():
    assert jobs_mod.school_year_for(datetime(2026, 12, 8)) == ("202627", "20260901")
    assert jobs_mod.school_year_for(datetime(2027, 3, 1)) == ("202627", "20260901")
    assert jobs_mod.school_year_for(datetime(2027, 9, 15)) == ("202728", "20270901")


def test_catchup_window_after_pc_off():
    from datetime import datetime, timedelta, timezone
    from t85.jobs import catchup_window
    now = datetime(2026, 12, 20, 8, tzinfo=timezone.utc)
    d, cap = timedelta(hours=72), timedelta(days=60)
    assert catchup_window({}, now, d, cap) == d
    # ultima scansione 2 ore fa: finestra standard
    assert catchup_window({"window_end": (now - timedelta(hours=2)).isoformat()}, now, d, cap) == d
    # PC spento 10 giorni: la finestra copre tutto il periodo più il margine
    w = catchup_window({"window_end": (now - timedelta(days=10)).isoformat()}, now, d, cap)
    assert w == timedelta(days=10, hours=6)
    # spento 6 mesi: limitata al massimo
    assert catchup_window({"window_end": (now - timedelta(days=180)).isoformat()}, now, d, cap) == cap
    assert catchup_window({"window_end": "rotto"}, now, d, cap) == d


def test_pvl_job_extends_window(monkeypatch):
    from datetime import datetime, timedelta, timezone
    import t85.jobs as j
    seen = {}

    def fake_fetch(client, **kw):
        seen.update(kw)
        return iter(())

    class FakeConn:
        def execute(self, *a, **k):
            class R:
                def fetchall(self_inner):
                    return []
            return R()

    class FakeRun:
        id = 1
    monkeypatch.setattr(j.pvl, "fetch", fake_fetch)
    last = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    out = j.job_anac_pvl(FakeConn(), FakeRun(), {"window_end": last})
    assert seen["lookback_hours"] >= 5 * 24 + 6
    assert "window_end" in out


def test_orphan_running_runs_closed_at_start(sched_env):
    s = sched_env[0]
    with s.connect() as conn:
        conn.execute("INSERT INTO t85.monitoring_runs (agent_code, job_name) VALUES ('A4', 'schools_crawl')")
        assert s.close_orphans(conn) == ["schools_crawl"]
        assert conn.execute("SELECT status FROM t85.monitoring_runs WHERE job_name = 'schools_crawl'"
                            ).fetchone()[0] == "failed"
