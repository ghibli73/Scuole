"""FASE 6: dashboard web locale ed email giornaliera."""
import hashlib
import io
from datetime import datetime, timedelta, timezone
from wsgiref.util import setup_testing_defaults

import psycopg
import pytest

from t85.notify import MailConfig, collect, daily_digest, render
from t85.web import Dashboard

NOW = datetime.now(timezone.utc)


@pytest.fixture()
def aconn(db_dsn):
    with psycopg.connect(db_dsn, autocommit=True) as c:
        c.execute("SET search_path = t85, public")
        yield c
        c.execute("TRUNCATE tenders, authorities, alerts, monitoring_runs, notifications_sent CASCADE")


def _tender(conn, key, title, *, score=80, status="aperta", relevant=True, days=20, region="FVG"):
    src = conn.execute("SELECT id FROM sources WHERE code='anac_pvl'").fetchone()[0]
    a = conn.execute("INSERT INTO authorities (name, is_school) VALUES (%s, true) RETURNING id",
                     (f"IC {key}",)).fetchone()[0]
    return conn.execute(
        """INSERT INTO tenders (fingerprint, title, authority_id, notice_type, status, deadline_at, deadline_verified,
               participation, is_relevant, commercial_score, category, region, province, primary_source_id,
               primary_source_url, last_verified_at)
           VALUES (%s, %s, %s, 'indagine_mercato', %s, %s, true, 'mepa', %s, %s, 'stage_linguistico', %s, 'UD',
                   %s, 'https://example.org/avviso', now()) RETURNING id""",
        (hashlib.sha256(key.encode()).hexdigest(), title, a, status, NOW + timedelta(days=days), relevant, score,
         region, src)).fetchone()[0]


def call(app, method, path, body=b"", headers=None):
    env = {"REQUEST_METHOD": method, "PATH_INFO": path.split("?")[0],
           "QUERY_STRING": path.split("?")[1] if "?" in path else "", "wsgi.input": io.BytesIO(body),
           "CONTENT_LENGTH": str(len(body)), "HTTP_HOST": "localhost:8085"}
    env.update(headers or {})
    setup_testing_defaults(env)
    out = {}

    def start(status, hdrs):
        out["status"], out["headers"] = status, dict(hdrs)
    data = b"".join(app(env, start))
    return out["status"], out["headers"], data.decode("utf-8")


def test_list_sorted_by_score_and_escaped(aconn, db_dsn):
    _tender(aconn, "a", "Stage linguistico a Malta", score=91)
    _tender(aconn, "b", "Viaggio <script>alert(1)</script>", score=55)
    _tender(aconn, "c", "Scuolabus", relevant=False)
    status, headers, page = call(Dashboard(db_dsn), "GET", "/")
    assert status.startswith("200") and "Content-Security-Policy" in headers
    assert page.index("Stage linguistico a Malta") < page.index("Viaggio &lt;script&gt;")
    assert "<script>" not in page and "Scuolabus" not in page
    assert "Aperte (2)" in page


def test_region_filter_and_views(aconn, db_dsn):
    _tender(aconn, "a", "Gara FVG", region="FVG")
    _tender(aconn, "b", "Gara Veneto", region="VEN")
    _tender(aconn, "c", "Gara incompleta", status="da_verificare")
    page = call(Dashboard(db_dsn), "GET", "/?vista=aperte&regione=VEN")[2]
    assert "Gara Veneto" in page and "Gara FVG" not in page
    page = call(Dashboard(db_dsn), "GET", "/?vista=da_verificare")[2]
    assert "Gara incompleta" in page and "Gara FVG" not in page


def test_follow_and_discard(aconn, db_dsn):
    t1 = _tender(aconn, "a", "Da seguire")
    t2 = _tender(aconn, "b", "Da scartare")
    app = Dashboard(db_dsn)
    origin = {"HTTP_ORIGIN": "http://localhost:8085", "CONTENT_TYPE": "application/x-www-form-urlencoded"}
    st, hd, _ = call(app, "POST", f"/gara/{t1}/decisione", b"decisione=seguo&nome=Anna&torna=/", origin)
    assert st.startswith("303") and hd["Location"] == "/"
    call(app, "POST", f"/gara/{t2}/decisione", b"decisione=scartata&torna=//evil.example", origin)
    page = call(app, "GET", "/")[2]
    assert "La segue Anna" in page and "Da scartare" not in page
    assert "Da scartare" in call(app, "GET", "/?vista=scartate")[2]
    assert "Da seguire" in call(app, "GET", "/?vista=seguite")[2]
    call(app, "POST", f"/gara/{t2}/decisione", b"decisione=annulla", origin)
    assert "Da scartare" in call(app, "GET", "/")[2]


def test_post_without_same_origin_is_refused(aconn, db_dsn):
    t1 = _tender(aconn, "a", "Gara")
    st, _, _ = call(Dashboard(db_dsn), "POST", f"/gara/{t1}/decisione", b"decisione=scartata",
                    {"HTTP_ORIGIN": "https://sito-esterno.example"})
    assert st.startswith("403")
    assert aconn.execute("SELECT count(*) FROM tender_feedback").fetchone()[0] == 0


def test_detail_page_shows_score_and_citations(aconn, db_dsn):
    t = _tender(aconn, "a", "Stage linguistico a Dublino")
    aconn.execute(
        """INSERT INTO classifications (tender_id, version, classifier, ruleset_version, category, is_relevant,
               confidence, reasons, score_relevance, score_value, score_t85_fit, score_time, score_completeness,
               score_proximity, score_explanation)
           VALUES (%s, 1, 'rules', 'x', 'stage_linguistico', true, 0.95, '[]', 30, 12, 20, 15, 8, 5,
                   '{"t85_fit": ["mete dei soggiorni linguistici (Irlanda): +8"]}')""", (t,))
    aconn.execute("""INSERT INTO documents (tender_id, kind, source_url, extraction_status, analysis)
                     VALUES (%s, 'lettera_invito', 'javascript:alert(1)', 'ok',
                     '{"fields": {"deadline_at": {"value": "2027-01-20", "quote": "entro il <b>20/01/2027</b>",
                     "page": 2}}}')""", (t,))
    st, _, page = call(Dashboard(db_dsn), "GET", f"/gara/{t}")
    assert st.startswith("200")
    assert "Irlanda" in page and "pag. 2" in page and "&lt;b&gt;20/01/2027" in page
    assert 'href="javascript' not in page
    assert call(Dashboard(db_dsn), "GET", "/gara/00000000-0000-0000-0000-000000000000")[0].startswith("404")


# -- email -----------------------------------------------------------------------

class FakeSMTP:
    sent = []

    def __init__(self, host, port, timeout=None):
        self.host, self.port = host, port

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, context=None):
        pass

    def login(self, user, password):
        assert password == "abcdabcdabcdabcd"

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)


CFG = MailConfig.from_env({"T85_SMTP_USER": "mittente@example.org", "T85_SMTP_PASSWORD": "abcd abcd abcd abcd",
                           "T85_MAIL_TO": "a@example.org, b@example.org"})


def test_mail_config_from_env():
    assert CFG.host == "smtp.gmail.com" and CFG.port == 587 and CFG.password == "abcdabcdabcdabcd"
    assert CFG.recipients == ["a@example.org", "b@example.org"]
    assert MailConfig.from_env({}) is None


def test_digest_sends_new_tenders_once(aconn):
    t = _tender(aconn, "a", "Stage linguistico <Malta>", score=91)
    soon = _tender(aconn, "b", "Viaggio a Roma", days=1)
    for tid in (t, soon):
        aconn.execute("INSERT INTO alerts (kind, severity, tender_id, message, dedup_key) VALUES "
                      "('nuova_opportunita', 'info', %s, 'x', %s)", (tid, f"nuova:{tid}"))
    FakeSMTP.sent = []
    assert daily_digest(aconn, cfg=CFG, smtp_factory=FakeSMTP) == "inviata"
    msg = FakeSMTP.sent[0]
    assert "2 nuove gare" in msg["Subject"] and "1 in scadenza" in msg["Subject"]
    html_part = msg.get_body(("html",)).get_content()
    assert "&lt;Malta&gt;" in html_part and "<Malta>" not in html_part
    assert html_part.index("Stage linguistico") < html_part.index("Viaggio a Roma")
    # secondo invio: niente nuove gare, resta solo la scadenza
    daily_digest(aconn, cfg=CFG, smtp_factory=FakeSMTP)
    assert "nessuna nuova gara" in FakeSMTP.sent[1]["Subject"]


def test_digest_skipped_without_config_and_excludes_discarded(aconn):
    t = _tender(aconn, "a", "Scartata")
    aconn.execute("INSERT INTO alerts (kind, severity, tender_id, message, dedup_key) VALUES "
                  "('nuova_opportunita', 'info', %s, 'x', 'k')", (t,))
    aconn.execute("INSERT INTO tender_feedback (tender_id, decision) VALUES (%s, 'scartata')", (t,))
    assert collect(aconn, None).new == []
    assert daily_digest(aconn, cfg=None) == "saltata"
    subject, text, _ = render(collect(aconn, None), "http://localhost:8085", NOW)
    assert "nessuna nuova gara" in subject and "Nessuna novita" in text


def test_school_name_from_text():
    from t85.schoolname import from_text
    assert from_text("Richiesta preventivi IIS Malignani Udine classi quarte") == "IIS Malignani Udine"
    assert from_text('Liceo Scientifico "G. Marinelli" - stage') == 'Liceo Scientifico "G. Marinelli"'
    assert from_text("viaggio istituto comprensivo di Tarcento a Roma") == "istituto comprensivo di Tarcento"
    assert from_text("Servizi di organizzazione viaggi [Codice iniziativa: 26PGR281]") is None


def test_school_highlighted_in_dashboard_and_email(aconn, db_dsn):
    src = aconn.execute("SELECT id FROM sources WHERE code='anac_pvl'").fetchone()[0]
    reg = aconn.execute("INSERT INTO authorities (name) VALUES ('REGIONE ESEMPIO') RETURNING id").fetchone()[0]
    t1 = aconn.execute(
        """INSERT INTO tenders (fingerprint, title, authority_id, notice_type, status, deadline_at, deadline_verified,
               participation, is_relevant, commercial_score, primary_source_id, primary_source_url, last_verified_at)
           VALUES (%s, 'Stage linguistico per IIS Malignani Udine', %s, 'bando', 'aperta', now() + interval '20 days',
                   true, 'mepa', true, 90, %s, 'https://x', now()) RETURNING id""",
        ("1" * 64, reg, src)).fetchone()[0]
    _tender(aconn, "scuola", "Viaggio a Roma")  # stazione appaltante = scuola "IC scuola"
    page = call(Dashboard(db_dsn), "GET", "/")[2]
    assert "<b>IIS Malignani Udine</b>" in page and "gara di REGIONE ESEMPIO" in page
    assert "<b>IC scuola</b>" in page
    assert "IIS Malignani Udine" in call(Dashboard(db_dsn), "GET", f"/gara/{t1}")[2]
    aconn.execute("INSERT INTO alerts (kind, severity, tender_id, message, dedup_key) VALUES "
                  "('nuova_opportunita', 'info', %s, 'x', 'n1')", (t1,))
    d = collect(aconn, None)
    assert d.new[0][3] == "IIS Malignani Udine · gara di REGIONE ESEMPIO"


def test_quality_report_and_status_page(aconn, db_dsn):
    from t85.quality import as_text, report
    _tender(aconn, "a", "Stage linguistico")
    txt = as_text(report(aconn))
    assert "anac_pvl" in txt and "SCUOLE" in txt
    st, _, page = call(Dashboard(db_dsn), "GET", "/stato")
    assert st.startswith("200") and "Stato del sistema" in page


def test_search_province_filter_and_export(aconn, db_dsn):
    import zipfile
    t = _tender(aconn, "a", "Stage linguistico a Malta", score=91)
    _tender(aconn, "b", "=HYPERLINK(\"http://x\") Viaggio a Roma", score=60)
    aconn.execute("UPDATE tenders SET province = 'PN' WHERE id <> %s", (t,))
    app = Dashboard(db_dsn)
    page = call(app, "GET", "/?cerca=malta")[2]
    assert "Stage linguistico a Malta" in page and "Viaggio a Roma" not in page
    page = call(app, "GET", "/?provincia=PN")[2]
    assert "Viaggio a Roma" in page and "Malta" not in page
    st, hd, body = call(app, "GET", "/esporta.csv?vista=aperte")
    assert st.startswith("200") and "attachment" in hd["Content-Disposition"]
    assert body.startswith("﻿Punteggio;Istituto") and "'=HYPERLINK" in body   # niente formule da Excel
    env = {"REQUEST_METHOD": "GET", "PATH_INFO": "/esporta.xlsx", "QUERY_STRING": "", "wsgi.input": io.BytesIO(),
           "HTTP_HOST": "localhost:8085"}
    setup_testing_defaults(env)
    data = b"".join(app(env, lambda s, h: None))
    z = zipfile.ZipFile(io.BytesIO(data))
    sheet = z.read("xl/worksheets/sheet1.xml").decode()
    assert "Stage linguistico a Malta" in sheet and "xl/workbook.xml" in z.namelist()


def test_calendar_overview_and_notifications(aconn, db_dsn):
    t = _tender(aconn, "a", "Stage linguistico a Dublino", score=88, days=3)
    aconn.execute("INSERT INTO alerts (kind, severity, message, dedup_key, tender_id) VALUES "
                  "('nuova_opportunita', 'info', 'Nuova gara <b>x</b>', 'k1', %s)", (t,))
    app = Dashboard(db_dsn)
    dl = aconn.execute("SELECT deadline_at FROM tenders WHERE id = %s", (t,)).fetchone()[0]
    from zoneinfo import ZoneInfo
    month = dl.astimezone(ZoneInfo("Europe/Rome")).strftime("%Y-%m")
    page = call(app, "GET", f"/calendario?mese={month}")[2]
    assert f"/gara/{t}" in page and "IC a" in page
    page = call(app, "GET", "/panoramica")[2]
    assert "<svg" in page and "Udine" in page and "/?provincia=UD" in page and "Stage linguistico a Dublino" in page
    import os
    os.environ["T85_MAIL_TO"] = "ufficio@example.org"
    try:
        page = call(app, "GET", "/notifiche")[2]
    finally:
        del os.environ["T85_MAIL_TO"]
    assert "Nuova gara &lt;b&gt;x&lt;/b&gt;" in page and "ufficio@example.org" in page
    aid = aconn.execute("SELECT id FROM alerts").fetchone()[0]
    st, _, _ = call(app, "POST", f"/allerta/{aid}/letta", b"", {"HTTP_ORIGIN": "http://localhost:8085"})
    assert st.startswith("303")
    assert aconn.execute("SELECT acknowledged_at IS NOT NULL FROM alerts").fetchone()[0]


def test_password_login_required_when_set(aconn, db_dsn):
    _tender(aconn, "a", "Stage linguistico a Malta", score=91)
    app = Dashboard(db_dsn, password="segreta-123")
    st, _, page = call(app, "GET", "/?regione=FVG")
    assert st.startswith("200") and "Password" in page and "Malta" not in page
    assert call(app, "GET", "/salute")[0].startswith("200")              # il controllo di salute resta libero
    assert call(app, "GET", "/esporta.csv")[2].count("Malta") == 0        # anche l'export chiede l'accesso
    origin = {"HTTP_ORIGIN": "http://localhost:8085", "CONTENT_TYPE": "application/x-www-form-urlencoded"}
    st, hd, page = call(app, "POST", "/accesso", b"password=sbagliata&dopo=/", origin)
    assert "non corretta" in page and "Set-Cookie" not in hd
    st, hd, _ = call(app, "POST", "/accesso", b"password=segreta-123&dopo=/?regione=FVG", origin)
    assert st.startswith("303") and hd["Location"] == "/?regione=FVG" and "HttpOnly" in hd["Set-Cookie"]
    cookie = {"HTTP_COOKIE": hd["Set-Cookie"].split(";")[0]}
    assert "Malta" in call(app, "GET", "/", headers=cookie)[2]
    assert "Malta" not in call(app, "GET", "/", headers={"HTTP_COOKIE": "t85s=9999999999.falso"})[2]
    assert "Malta" not in call(Dashboard(db_dsn, password="altra-password"), "GET", "/", headers=cookie)[2]


def test_serve_refuses_network_without_password(monkeypatch):
    from t85.web import serve
    monkeypatch.setenv("T85_DASHBOARD_BIND", "0.0.0.0")
    monkeypatch.delenv("T85_DASHBOARD_PASSWORD", raising=False)
    with pytest.raises(SystemExit):
        serve("postgresql://x/y", port=0)


def test_big_tenders_view(aconn, db_dsn):
    # utente 2026-12-14: Consip, CUC e gare sopra soglia tornano nella ricerca, con una vista dedicata
    big = _tender(aconn, "a", "Servizi viaggi di istruzione CUC")
    aconn.execute("UPDATE tenders SET estimated_value = 1500000 WHERE id = %s", (big,))
    consip = _tender(aconn, "b", "Ordinativo AQ viaggi", status="da_verificare")
    aconn.execute("UPDATE tenders SET relevance_note = 'gara grande: Accordo Quadro Consip', deadline_at = NULL"
                  " WHERE id = %s", (consip,))
    _tender(aconn, "c", "Piccola uscita didattica")
    page = call(Dashboard(db_dsn), "GET", "/?vista=grandi")[2]
    assert "Gare grandi (2)" in page and "Servizi viaggi di istruzione CUC" in page
    assert "Ordinativo AQ viaggi" in page and "Piccola uscita didattica" not in page
    assert "Gara grande</span>" in call(Dashboard(db_dsn), "GET", "/")[2]
