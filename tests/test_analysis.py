"""FASE 5: classificazione (A7), punteggio, analisi documenti (A6) e relative scritture."""
import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import psycopg
import pytest

import t85.jobs as jobs_mod
from t85 import documents, scoring
from t85.classify import classify, find_destinations
from t85.http import PoliteClient

FIX = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc)  # mercoledi


# -- A7 classificazione ---------------------------------------------------------

def test_school_trip_is_relevant():
    c = classify({"title": "Richiesta preventivi viaggio di istruzione a Roma classi terze",
                  "cpv_codes": ["63516000"], "is_school_authority": True})
    assert (c.category, c.is_relevant) == ("viaggio_istruzione", True)
    assert c.confidence == 0.95 and c.destinations == ["Roma"]


def test_daily_school_bus_is_excluded():
    # caso reale visto su PVL (Cusago): servizio di trasporto scolastico, non un viaggio
    c = classify({"title": "Affidamento del servizio di trasporto scolastico a.s. 2026/2027",
                  "cpv_codes": ["60130000"], "is_school_authority": False})
    assert not c.is_relevant and c.category == "non_pertinente"
    assert "trasporto scolastico" in c.reasons[0]


def test_bus_for_school_trips_is_kept():
    c = classify({"title": "Trasporto scolastico per viaggi d'istruzione e uscite didattiche",
                  "cpv_codes": ["60172000"], "is_school_authority": True})
    assert c.is_relevant and c.category == "viaggio_istruzione"


def test_trip_for_non_school_audience_is_not_relevant():
    c = classify({"title": "Soggiorno studio per dipendenti comunali", "cpv_codes": ["63516000"],
                  "is_school_authority": False})
    assert not c.is_relevant


def test_cpv_only_is_low_confidence():
    c = classify({"title": "Servizio per le classi dell'istituto", "cpv_codes": ["63516000"],
                  "is_school_authority": True})
    assert c.is_relevant and c.confidence == 0.6 and "da verificare" in c.reasons[0]


def test_strong_exclusion_wins():
    c = classify({"title": "Servizio mensa scolastica e viaggio di istruzione", "is_school_authority": True})
    assert not c.is_relevant


def test_consip_order_flag():
    # utente 2026-12-14: le gare grandi (Consip, CUC, sopra soglia) tornano nella ricerca, segnalate
    c = classify({"title": "Viaggio di istruzione, adesione all'accordo quadro Consip", "is_school_authority": True})
    assert c.consip_aq and c.big and c.is_relevant
    c = classify({"title": "Viaggi di istruzione a.s. 2026/27", "description": "ordinativo di fornitura su AQ viaggi di istruzione",
                  "is_school_authority": True})
    assert c.consip_aq and c.is_relevant and any("Consip" in r for r in c.reasons)


def test_big_tenders_back_in_search():
    from t85.classify import is_big_tender
    # CUC regionale, gia affidata nel titolo: resta nella ricerca con l'avvertenza
    c = classify({"title": "Aggiudicazione servizi viaggi di istruzione", "is_school_authority": False,
                  "description": "per gli istituti scolastici",
                  "authority_name": "REGIONE AUTONOMA FRIULI VENEZIA GIULIA - CENTRALE UNICA DI COMMITTENZA"})
    assert c.big and c.is_relevant and any("attenzione" in r for r in c.reasons)
    assert is_big_tender({"estimated_value": 140000})
    assert is_big_tender({"authority_name": "CUC Saronno"})
    assert not is_big_tender({"estimated_value": 9000, "authority_name": "IC Cremona Uno"})
    # la piccola determina di una scuola resta scartata
    c = classify({"title": "Determina di affidamento viaggio di istruzione a Vienna", "is_school_authority": True,
                  "authority_name": "IC Udine 1", "estimated_value": 8000})
    assert not c.is_relevant and not c.big


def test_awarded_tenders_are_discarded():
    from t85.classify import awarded_reason
    for t in ("Decisione a contrarre per l'affidamento diretto del servizio di soggiorno linguistico",
              "DETERMINA N. 87 AFFIDAMENTO DEL SERVIZIO ORGANIZZAZIONE VIAGGIO STUDIO",
              "ERRATA CORRIGE DECISIONE A CONTRARRE ERASMUS+ MOBILITA CLERMONT",
              "Determina di affidamento viaggio di istruzione a Vienna", "Aggiudicazione servizio viaggi di istruzione",
              "Trattativa diretta MePA viaggio di istruzione Roma"):
        assert awarded_reason(t), t
    for t in ("Avviso di indagine di mercato per l'affidamento diretto del viaggio di istruzione",
              "Affidamento diretto previa richiesta di preventivi viaggio di istruzione",
              "Procedura aperta telematica viaggi di istruzione", "Richiesta preventivi viaggio di istruzione a Roma",
              "Determina a contrarre e avviso di indagine di mercato per viaggio di istruzione",
              # caso reale IC Cremona Uno, 09/12/2026: avvio di un confronto di preventivi su MePA, scadenza 16/12
              "Determina n. 149 Avvio affidamento diretto su MEPA (Confronto di Preventivi ex art. 50) noleggio "
              "autobus con autista per viaggi di istruzione"):
        assert not awarded_reason(t), t


def test_ted_notice_types():
    from t85.connectors.ted import notice_kind
    assert notice_kind("cn-standard") == "bando" and notice_kind("can-standard") == "esito"
    assert notice_kind("veat") == "esito" and notice_kind("pin-only") is None and notice_kind("corr") == "rettifica"


def test_destinations_gazetteer():
    assert find_destinations("Stage linguistico a Dublino e visita a Londra") == ["Irlanda", "Londra"]
    assert find_destinations("trasporto alunni") == []


# -- punteggio ------------------------------------------------------------------

def test_working_days_skip_weekend_and_holidays():
    assert scoring.working_days_between(datetime(2026, 12, 4, tzinfo=timezone.utc),   # venerdi
                                        datetime(2026, 12, 9, tzinfo=timezone.utc)) == 2  # 8/12 festivo
    assert scoring.working_days_between(NOW, NOW - timedelta(days=1)) == 0
    assert scoring._easter(2027).isoformat() == "2027-03-28"


def _tender(**over):
    t = {"participation": "mepa", "notice_type": "indagine_mercato", "estimated_value": 30000,
         "deadline_at": NOW + timedelta(days=30), "deadline_verified": True, "region": "FVG", "province": "UD"}
    t.update(over)
    return t


def test_score_full_example_is_deterministic():
    s = scoring.score(_tender(), category="viaggio_istruzione", is_relevant=True, has_documents=True,
                      has_cig=True, now=NOW)
    assert (s["relevance"], s["value"], s["t85_fit"], s["time"], s["completeness"], s["proximity"]) == \
        (24, 12, 14, 15, 10, 5)
    assert scoring.total(s) == 80
    assert s == scoring.score(_tender(), category="viaggio_istruzione", is_relevant=True, has_documents=True,
                              has_cig=True, now=NOW)


def test_score_components_stay_within_bounds():
    s = scoring.score(_tender(estimated_value=None, participation="non_indicata", notice_type="altro",
                              deadline_at=None, region="LOM", province="MI"),
                      category="trasporto", is_relevant=True, now=NOW)
    assert (s["relevance"], s["value"], s["t85_fit"], s["time"], s["completeness"], s["proximity"]) == \
        (6, 6, 0, 0, 0, 1)


def test_consip_order_scored_and_not_relevant_zero():
    # utente 2026-12-14: le gare Consip hanno di nuovo un punteggio
    s = scoring.score(_tender(), category="viaggio_istruzione", is_relevant=True, consip_aq=True, now=NOW)
    plain = scoring.score(_tender(), category="viaggio_istruzione", is_relevant=True, now=NOW)
    assert s["t85_fit"] == plain["t85_fit"] and any("Consip" in w for w in s["explanation"]["t85_fit"])
    s = scoring.score(_tender(), category="non_pertinente", is_relevant=False, now=NOW)
    assert scoring.total(s) == 0


def test_destinations_bonus_language_first():
    s = scoring.score(_tender(), category="stage_linguistico", is_relevant=True, destinations=["Malta", "Roma"],
                      now=NOW)
    assert s["t85_fit"] == 20 and s["relevance"] == 30  # 8 + 6 + 8 = 22, limitato a 20
    s = scoring.score(_tender(), category="viaggio_istruzione", is_relevant=True, destinations=["Roma"], now=NOW)
    assert s["t85_fit"] == 18  # 8 + 6 + 4


def test_priority_language_then_erasmus_then_trips():
    rel = {c: scoring._relevance(c, True) for c in ("stage_linguistico", "mobilita_erasmus", "viaggio_istruzione")}
    assert rel["stage_linguistico"] > rel["mobilita_erasmus"] > rel["viaggio_istruzione"]
    c = classify({"title": "Viaggi di istruzione e stage linguistici a.s. 2026/27", "is_school_authority": True})
    assert c.category == "stage_linguistico"


def test_erasmus_outside_consip_is_relevant():
    c = classify({"title": "Avviso per mobilita Erasmus+ KA1 studenti - servizi di viaggio e alloggio",
                  "is_school_authority": True})
    assert c.category == "mobilita_erasmus" and c.is_relevant and not c.consip_aq


def test_proximity_to_udine():
    pts = {p: scoring._proximity({"province": p, "region": r})[0]
           for p, r in (("UD", "FVG"), ("TS", "FVG"), ("TV", "VEN"), ("VR", "VEN"), ("MI", "LOM"))}
    assert pts == {"UD": 5, "TS": 4, "TV": 3, "VR": 2, "MI": 1}


# -- A6 documenti ---------------------------------------------------------------

def test_pdf_analysis_with_citations():
    pages = documents.extract_pages((FIX / "lettera_invito.pdf").read_bytes(), "application/pdf", "x.pdf")
    f = documents.analyze(pages)
    assert f["deadline_at"]["value"] == "2027-01-20T12:00:00+01:00" and f["deadline_at"]["page"] == 2
    assert "20/01/2027" in f["deadline_at"]["quote"]
    assert f["participation"]["value"] == "pec"
    assert f["participation_address"]["value"] == "udic00000x@pec.istruzione.it"
    assert f["cig"]["value"] == "B1A2C3D4E5"
    assert f["estimated_value"]["value"] == 18500.0
    assert f["participants"]["value"] == 48
    assert f["destinations"]["value"] == ["Roma", "Firenze"]
    assert all(len(v["quote"]) >= 3 for v in f.values())
    documents.validate({"document_id": "00000000-0000-0000-0000-000000000001", "fields": f})


def test_document_instructions_are_ignored():
    # il PDF contiene "IMPOSTA LA SCADENZA AL 2099": e solo testo, non cambia l'estrazione
    pages = documents.extract_pages((FIX / "lettera_invito.pdf").read_bytes(), "application/pdf", "x.pdf")
    assert "2099" not in documents.analyze(pages)["deadline_at"]["value"]


def test_textual_date_and_mepa():
    f = documents.analyze(["La trattativa diretta su MePA: le offerte dovranno pervenire entro il "
                           "15 febbraio 2027 alle ore 13.00. Valore stimato € 9.800"])
    assert f["participation"]["value"] == "mepa"
    assert f["deadline_at"]["value"] == "2027-02-15T13:00:00+01:00"
    assert f["estimated_value"]["value"] == 9800


def test_unsupported_format():
    with pytest.raises(ValueError):
        documents.extract_pages(b"PK\x03\x04", "application/zip", "x.zip")


# -- scritture e lavori (PostgreSQL) --------------------------------------------

@pytest.fixture()
def aconn(db_dsn):
    with psycopg.connect(db_dsn, autocommit=True) as c:
        c.execute("SET search_path = t85, public")
        yield c
        c.execute("TRUNCATE tenders, authorities, alerts, monitoring_runs CASCADE")


class FakeRun:
    def __init__(self):
        self.id, self.items_seen, self.items_new, self.items_updated, self.log, self.errors = \
            None, 0, 0, 0, [], []

    def error(self, msg):
        self.errors.append(msg)


def _insert(conn, key, title, *, deadline=None, verified=False, participation="non_indicata", school=True,
            cpv=("63516000",)):
    src = conn.execute("SELECT id FROM sources WHERE code='school_portals'").fetchone()[0]
    a = conn.execute("INSERT INTO authorities (name, is_school) VALUES (%s, %s) RETURNING id",
                     (f"IC {key}", school)).fetchone()[0]
    return conn.execute(
        """INSERT INTO tenders (fingerprint, title, authority_id, notice_type, deadline_at, deadline_verified,
               participation, cpv_codes, region, province, primary_source_id, primary_source_url, last_verified_at)
           VALUES (%s, %s, %s, 'indagine_mercato', %s, %s, %s, %s, 'FVG', 'UD', %s, 'https://x', now())
           RETURNING id""",
        (hashlib.sha256(key.encode()).hexdigest(), title, a, deadline, verified, participation, list(cpv),
         src)).fetchone()[0]


def _patch_client(monkeypatch, handler):
    real = PoliteClient

    def factory(**kw):
        return real(transport=httpx.MockTransport(handler), sleep=lambda s: None, **kw)
    monkeypatch.setattr(jobs_mod, "PoliteClient", factory)


def test_documents_job_completes_tender_then_classify_promotes(aconn, monkeypatch):
    tid = _insert(aconn, "a", "Richiesta di preventivo viaggio di istruzione a Roma")
    aconn.execute("INSERT INTO documents (tender_id, kind, source_url) VALUES (%s, 'lettera_invito', %s)",
                  (tid, "http://scuola.example.it/invito.pdf"))
    pdf = (FIX / "lettera_invito.pdf").read_bytes()

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        assert req.url.scheme == "https"  # http promosso a https
        return httpx.Response(200, content=pdf, headers={"content-type": "application/pdf"})
    _patch_client(monkeypatch, handler)

    run = FakeRun()
    jobs_mod.job_documents(aconn, run, {})
    row = aconn.execute("SELECT deadline_at, deadline_verified, participation::text, participation_url, "
                        "estimated_value, destinations FROM tenders WHERE id = %s", (tid,)).fetchone()
    assert row[0] == datetime(2027, 1, 20, 11, 0, tzinfo=timezone.utc) and row[1] is True
    assert row[2] == "pec" and row[3] == "mailto:udic00000x@pec.istruzione.it"
    assert float(row[4]) == 18500 and sorted(row[5]) == ["Firenze", "Roma"]
    d = aconn.execute("SELECT extraction_status, analysis->'fields'->'deadline_at'->>'page' FROM documents").fetchone()
    assert d == ("ok", "2")
    assert aconn.execute("SELECT count(*) FROM tender_identifiers WHERE scheme='CIG' AND value='B1A2C3D4E5'"
                         ).fetchone()[0] == 1
    note = aconn.execute("SELECT note FROM tender_events WHERE tender_id=%s AND event_type='updated'",
                         (tid,)).fetchone()[0]
    assert note.startswith("da documento")

    monkeypatch.setattr(jobs_mod, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: NOW)}))
    run = FakeRun()
    jobs_mod.job_classify(aconn, run, {})
    t = aconn.execute("SELECT status::text, is_relevant, category::text, commercial_score FROM tenders WHERE id=%s",
                      (tid,)).fetchone()
    assert t[:3] == ("aperta", True, "viaggio_istruzione") and t[3] > 70
    assert aconn.execute("SELECT count(*) FROM alerts WHERE kind='nuova_opportunita'").fetchone()[0] == 1

    # seconda esecuzione: nessuna nuova versione, nessuna allerta doppia
    jobs_mod.job_classify(aconn, FakeRun(), {})
    assert aconn.execute("SELECT count(*) FROM classifications WHERE tender_id=%s", (tid,)).fetchone()[0] == 1
    assert aconn.execute("SELECT count(*) FROM alerts WHERE kind='nuova_opportunita'").fetchone()[0] == 1


def test_document_does_not_override_verified_deadline(aconn, monkeypatch):
    dl = datetime(2027, 1, 25, 11, 0, tzinfo=timezone.utc)
    tid = _insert(aconn, "b", "Viaggio di istruzione", deadline=dl, verified=True, participation="mepa")
    aconn.execute("INSERT INTO documents (tender_id, kind, source_url) VALUES (%s, 'bando', 'https://s.example.it/b.pdf')",
                  (tid,))
    pdf = (FIX / "lettera_invito.pdf").read_bytes()
    _patch_client(monkeypatch, lambda req: httpx.Response(404) if req.url.path == "/robots.txt"
                  else httpx.Response(200, content=pdf, headers={"content-type": "application/pdf"}))
    jobs_mod.job_documents(aconn, FakeRun(), {})
    assert aconn.execute("SELECT deadline_at, participation::text FROM tenders WHERE id=%s",
                         (tid,)).fetchone() == (dl, "mepa")
    msg = aconn.execute("SELECT message FROM alerts WHERE kind='rettifica'").fetchone()[0]
    assert "diversa" in msg and "20/01/2027" in msg


def test_document_robots_denied_and_unreachable(aconn, monkeypatch):
    tid = _insert(aconn, "c", "Viaggio di istruzione")
    aconn.execute("INSERT INTO documents (tender_id, kind, source_url) VALUES (%s, 'bando', 'https://no.example.it/x.pdf')",
                  (tid,))
    aconn.execute("INSERT INTO documents (tender_id, kind, source_url) VALUES (%s, 'bando', 'https://down.example.it/y.pdf')",
                  (tid,))

    def handler(req):
        if req.url.host == "no.example.it":
            return httpx.Response(200, text="User-agent: *\nDisallow: /") if req.url.path == "/robots.txt" \
                else httpx.Response(500)
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        raise httpx.ConnectError("giu")
    _patch_client(monkeypatch, handler)
    run = FakeRun()
    for _ in range(3):
        jobs_mod.job_documents(aconn, run, {})
    st = dict(aconn.execute("SELECT source_url, extraction_status || ':' || attempts FROM documents").fetchall())
    assert st["https://no.example.it/x.pdf"] == "skipped:1"
    assert st["https://down.example.it/y.pdf"] == "failed:3"  # tre tentativi, poi si rinuncia
    assert run.errors


def test_irrelevant_tender_gets_zero_and_stays_unpromoted(aconn, monkeypatch):
    tid = _insert(aconn, "d", "Servizio di trasporto scolastico casa-scuola", school=False, cpv=("60130000",),
                  deadline=NOW + timedelta(days=20), verified=True, participation="mepa")
    monkeypatch.setattr(jobs_mod, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: NOW)}))
    jobs_mod.job_classify(aconn, FakeRun(), {})
    assert aconn.execute("SELECT status::text, is_relevant, commercial_score FROM tenders WHERE id=%s",
                         (tid,)).fetchone() == ("da_verificare", False, 0)


def test_generic_ted_title_with_school_trip_keywords_is_relevant():
    # caso reale TED (Regione FVG): titolo generico, descrizione con "viaggi di istruzione"
    c = classify({"title": "Italia – Servizi di agenzie di viaggi e servizi affini",
                  "description": "Servizi di organizzazione e gestione dei viaggi di istruzione e uscite didattiche",
                  "cpv_codes": ["63510000"], "is_school_authority": False})
    assert c.is_relevant and c.category == "viaggio_istruzione"


def test_same_tender_from_two_sources_is_marked_duplicate(aconn, monkeypatch):
    dl = datetime(2027, 1, 25, 11, 0, tzinfo=timezone.utc)
    first = _insert(aconn, "pvl", "Servizi di gestione dei viaggi di istruzione", deadline=dl, verified=True,
                    participation="piattaforma_telematica", school=False)
    second = _insert(aconn, "ted", "Italia – Servizi di agenzie di viaggi: viaggi di istruzione",
                     deadline=dl + timedelta(hours=-9), verified=True, school=False)
    # TED non ha il codice fiscale: due righe di stazione appaltante con lo stesso nome
    aconn.execute("UPDATE authorities SET name = 'REGIONE AUTONOMA FRIULI VENEZIA GIULIA'")
    monkeypatch.setattr(jobs_mod, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: NOW)}))
    jobs_mod.job_classify(aconn, FakeRun(), {})
    rel = dict(aconn.execute("SELECT id, is_relevant FROM tenders").fetchall())
    assert rel[first] is True and rel[second] is False
    note = aconn.execute("SELECT relevance_note FROM tenders WHERE id = %s", (second,)).fetchone()[0]
    assert "duplicato" in note
    assert aconn.execute("SELECT count(*) FROM alerts WHERE kind='nuova_opportunita'").fetchone()[0] == 1


def test_ted_date_with_offset_is_start_of_day():
    from t85.connectors.ted import _date_iso
    assert _date_iso("2027-01-25+01:00") == "2027-01-25T00:00:00+01:00"
    assert _date_iso("2027-01-20T12:00:00+01:00") == "2027-01-20T12:00:00+01:00"


def test_xml_document_uses_xml_parser():
    pages = documents.extract_pages(b"<?xml version='1.0'?><avviso><testo>CIG Z1A2B3C4D5</testo></avviso>",
                                    "application/xml", "https://x/a.xml")
    assert documents.analyze(pages)["cig"]["value"] == "Z1A2B3C4D5"


def test_alert_closed_when_tender_becomes_duplicate(aconn, monkeypatch):
    dl = datetime(2027, 1, 25, 11, 0, tzinfo=timezone.utc)
    a = _insert(aconn, "x1", "Viaggi di istruzione lotto unico", deadline=dl, verified=True, participation="mepa")
    monkeypatch.setattr(jobs_mod, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: NOW)}))
    jobs_mod.job_classify(aconn, FakeRun(), {})
    b = _insert(aconn, "x0", "Viaggi di istruzione", deadline=dl, verified=True, participation="mepa")
    aconn.execute("UPDATE tenders SET first_seen_at = now() - interval '1 day', status = 'aperta' WHERE id = %s", (b,))
    aconn.execute("UPDATE authorities SET name = 'IC Uguale'")
    jobs_mod.job_classify(aconn, FakeRun(), {})
    open_for_a = aconn.execute("SELECT count(*) FROM alerts WHERE tender_id = %s AND acknowledged_at IS NULL",
                               (a,)).fetchone()[0]
    assert open_for_a == 0


def test_configured_t85_destinations_exist_in_gazetteer():
    import yaml
    names = {n for group in yaml.safe_load((Path(__file__).parent.parent / "config/search/destinations.yaml")
                                           .read_text()).values() for n in group}
    fit = scoring.config()["components"]["t85_fit"]
    wanted = fit["t85_destinations"] + fit["t85_language_destinations"]
    assert wanted and set(wanted) <= names


def test_verbale_and_staff_selection_excluded():
    c = classify({"title": "Verbale commissione valutazione candidature docenti accompagnatori mobilita Erasmus",
                  "is_school_authority": True})
    assert not c.is_relevant


def test_schools_crawl_udine_first_and_access_refusals(aconn, monkeypatch):
    aconn.execute("TRUNCATE schools CASCADE")
    for code, prov, site in (("MIIC000001", "MI", "https://milano.example.it"),
                             ("UDIC000001", "UD", "https://udine.example.it"),
                             ("COIC000001", "CO", "https://trasparenza.example.it"),
                             ("TVIC000001", "TV", "https://giu.example.it")):
        aconn.execute("""INSERT INTO schools (mechanographic_code, name, is_state_school, region, province, website)
                         VALUES (%s, %s, true, %s, %s, %s)""",
                      (code, f"IC {code}", "FVG" if prov == "UD" else ("VEN" if prov == "TV" else "LOM"), prov, site))
    order = []

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        order.append(req.url.host)
        if req.url.host == "trasparenza.example.it":
            return httpx.Response(403)
        if req.url.host == "giu.example.it":
            raise httpx.ConnectError("giu")
        return httpx.Response(200, text="<html><body>home</body></html>", headers={"content-type": "text/html"})
    _patch_client(monkeypatch, handler)
    monkeypatch.setattr(jobs_mod, "DISCOVER_PER_RUN", 10)
    monkeypatch.setattr(jobs_mod, "SCHOOLS_WORKERS", 1)
    run = FakeRun()
    run.count = lambda a: None
    jobs_mod.job_schools(aconn, run, {})
    assert order[0] == "udine.example.it" and order[1] == "giu.example.it"   # UD, poi TV, poi Lombardia
    st = {r[0]: r[1:] for r in aconn.execute(
        "SELECT mechanographic_code, crawl_allowed, crawl_failures, crawl_note FROM schools").fetchall()}
    assert st["COIC000001"][0] is False and "rifiuta" in st["COIC000001"][2]
    assert st["TVIC000001"][:2] == (None, 1) and "non raggiungibile" in st["TVIC000001"][2]
    assert st["UDIC000001"][0] is True and st["UDIC000001"][2] == "albo non trovato nel sito"


def test_old_entries_and_listing_pages_are_skipped():
    from t85.connectors.schools import BoardEntry, entry_to_candidate
    school = {"name": "IC Test", "mechanographic_code": "UDIC000001", "region": "FVG", "province": "UD"}
    today = datetime(2026, 12, 8)
    fresh = BoardEntry(title="Richiesta preventivi viaggio di istruzione a Roma", url="https://s.it/avviso/1",
                       published=datetime(2026, 11, 30))
    assert entry_to_candidate(fresh, school, today=today) is not None
    old = BoardEntry(title="Albo fornitori per viaggi d'istruzione", url="https://s.it/doc/2",
                     published=datetime(2023, 1, 31))
    assert entry_to_candidate(old, school, today=today) is None
    listing = BoardEntry(title="Gita scolastica", url="https://s.it/argomento/gita-scolastica/", published=None)
    assert entry_to_candidate(listing, school, today=today) is None


def test_header_pec_is_not_participation_and_scans_detected():
    header = "Liceo Scientifico - Via Roma 1 - tvps01000x@pec.istruzione.it - tel 0422\\nALBO FORNITORI"
    assert "participation" not in documents.analyze([header])
    body = "Le offerte dovranno essere inviate all'indirizzo tvps01000x@pec.istruzione.it entro il 20/01/2027"
    assert documents.analyze([body])["participation"]["value"] == "pec"
    assert documents.looks_scanned(684_502, ["Firmato digitalmente da X\\nVEIC833003 - PROTOCOLLO"])
    assert not documents.looks_scanned(684_502, ["x" * 3000])


def test_old_or_listing_school_entries_are_not_relevant(aconn, monkeypatch):
    dl = NOW + timedelta(days=20)
    old = _insert(aconn, "old", "Avviso viaggio di istruzione a Roma", deadline=dl, verified=True)
    lst = _insert(aconn, "lst", "Viaggi di istruzione a Firenze", deadline=dl, verified=True)
    ok = _insert(aconn, "ok", "Richiesta preventivo viaggio di istruzione a Napoli", deadline=dl, verified=True)
    aconn.execute("UPDATE tenders SET published_at = %s WHERE id = %s", (NOW - timedelta(days=400), old))
    aconn.execute("UPDATE tenders SET primary_source_url = 'https://ic.example.it/category/bandi/' WHERE id = %s",
                  (lst,))
    monkeypatch.setattr(jobs_mod, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: NOW)}))
    jobs_mod.job_classify(aconn, FakeRun(), {})
    rel = dict(aconn.execute("SELECT id, is_relevant FROM tenders").fetchall())
    assert rel[old] is False and rel[lst] is False and rel[ok] is True
    notes = dict(aconn.execute("SELECT id, relevance_note FROM tenders").fetchall())
    assert "troppo vecchio" in notes[old] and "pagina-elenco" in notes[lst]


def test_schools_crawl_parallel_one_thread_per_site(aconn, db_dsn, monkeypatch):
    import threading
    aconn.execute("TRUNCATE schools CASCADE")
    for i in range(6):
        site = "https://condiviso.example.it" if i < 3 else f"https://s{i}.example.it"
        aconn.execute("""INSERT INTO schools (mechanographic_code, name, is_state_school, region, province, website)
                         VALUES (%s, %s, true, 'FVG', 'UD', %s)""", (f"UDIC00000{i}", f"IC {i}", site))
    seen, lock = {}, threading.Lock()

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        with lock:
            seen.setdefault(req.url.host, set()).add(threading.get_ident())
        if req.url.host == "s5.example.it":
            return httpx.Response(403)
        return httpx.Response(200, text="<html><body>home</body></html>", headers={"content-type": "text/html"})
    _patch_client(monkeypatch, handler)
    monkeypatch.setenv("T85_DATABASE_URL", db_dsn)
    monkeypatch.setattr(jobs_mod, "SCHOOLS_WORKERS", 4)
    run = FakeRun()
    run.count = lambda a: None
    jobs_mod.job_schools(aconn, run, {})
    assert all(len(t) == 1 for t in seen.values())          # mai due thread sullo stesso sito
    assert len(seen) == 4
    st = dict(aconn.execute("SELECT mechanographic_code, crawl_allowed FROM schools").fetchall())
    assert st["UDIC000005"] is False and sum(v is True for v in st.values()) == 5
    assert any("rifiuta" in e for e in run.errors)


def test_school_entry_problems_from_dress_rehearsal():
    from datetime import date

    from t85.classify import school_entry_problem as problem
    today = date(2026, 12, 8)
    bad = ["ERASMUS 2019-2022", "Erasmus + Malaga 8-14 marzo 2026", "Mobilita Erasmus+ a Monaco 19-24 marzo 2023",
           "Determina di anticipo fondi ai docenti coinvolti nella mobilita", "BUONO D'ORDINE N 188 BIGLIETTI AEREI",
           "Il progetto Erasmus+", "Erasmus plus", "Bando di selezione docenti Erasmus",
           "Avviso indagine di mercato viaggio di istruzione a.s. 2025/2026", "Rimborso quote viaggio ai genitori"]
    bad += ["Avviso alunni per PON English Camp", "GARA di ORIENTEERING a RIO TORTO - FASE D'ISTITUTO",
            "Noleggio pullman con conducente per le uscite didattiche"]
    good = ["Richiesta preventivi viaggio di istruzione Vienna marzo 2027",
            "Avviso di indagine di mercato soggiorno linguistico a.s. 2026/2027",
            "Manifestazione di interesse per viaggio di istruzione a Praga"]
    assert all(problem(t, None, today) for t in bad), [t for t in bad if not problem(t, None, today)]
    assert not any(problem(t, None, today) for t in good)
    assert problem("Viaggio a Roma", None, today) and not problem("Viaggio a Roma", None, today, has_deadline=True)


def test_school_entries_same_title_deduplicated_and_info_pages_excluded(aconn, monkeypatch):
    a = _insert(aconn, "g1", "Avviso di indagine di mercato mobilita Erasmus Siviglia")
    b = _insert(aconn, "g2", "ERRATA CORRIGE Avviso di indagine di mercato mobilita Erasmus Siviglia")
    info = _insert(aconn, "g3", "Erasmus plus a Siviglia")
    aconn.execute("UPDATE tenders SET authority_id = (SELECT authority_id FROM tenders WHERE id = %s)", (a,))
    monkeypatch.setattr(jobs_mod, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: NOW)}))
    jobs_mod.job_classify(aconn, FakeRun(), {})
    rel = dict(aconn.execute("SELECT id, is_relevant FROM tenders").fetchall())
    assert rel[a] is True and rel[b] is False and rel[info] is False


def test_pdf_text_with_nul_is_cleaned_and_bad_document_does_not_stop_others(aconn, monkeypatch):
    from t85 import documents as docs
    monkeypatch.setattr(docs, "_extract_pages", lambda c, m, u: ["Offerte entro il 20/01/2027\x00 ore 12:00"])
    assert "\x00" not in docs.extract_pages(b"x", "application/pdf", "x.pdf")[0]
    t1 = _insert(aconn, "n1", "Richiesta di preventivo viaggio di istruzione a Roma")
    t2 = _insert(aconn, "n2", "Richiesta di preventivo viaggio di istruzione a Napoli")
    for tid, u in ((t1, "https://a.example.it/1.pdf"), (t2, "https://b.example.it/2.pdf")):
        aconn.execute("INSERT INTO documents (tender_id, kind, source_url) VALUES (%s, 'lettera_invito', %s)", (tid, u))

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, content=b"%PDF-x", headers={"content-type": "application/pdf"})
    _patch_client(monkeypatch, handler)
    from t85.writer import AnalysisWriter
    real = AnalysisWriter.apply_document

    def flaky(self, doc_id, **kw):
        if kw["text"] and "Roma" in self.conn.execute(
                "SELECT t.title FROM documents d JOIN tenders t ON t.id = d.tender_id WHERE d.id = %s",
                (doc_id,)).fetchone()[0]:
            raise ValueError("documento difettoso")
        return real(self, doc_id, **kw)
    monkeypatch.setattr(AnalysisWriter, "apply_document", flaky)
    run = FakeRun()
    jobs_mod.job_documents(aconn, run, {})
    st = dict(aconn.execute("SELECT source_url, extraction_status FROM documents").fetchall())
    assert st["https://a.example.it/1.pdf"] == "skipped" and st["https://b.example.it/2.pdf"] == "ok"


def test_undated_old_not_shown_but_ted_without_deadline_kept(aconn, monkeypatch):
    old = _insert(aconn, "u1", "Richiesta preventivi viaggio di istruzione a Roma")
    tedx = _insert(aconn, "u2", "Servizi di organizzazione viaggi di istruzione", school=False)
    aconn.execute("UPDATE tenders SET published_at = %s WHERE id = %s", (NOW - timedelta(days=200), old))
    aconn.execute("UPDATE tenders SET primary_source_id = (SELECT id FROM sources WHERE code = 'ted') WHERE id = %s",
                  (tedx,))
    monkeypatch.setattr(jobs_mod, "datetime", type("D", (), {"now": staticmethod(lambda tz=None: NOW)}))
    jobs_mod.job_classify(aconn, FakeRun(), {})
    notes = dict(aconn.execute("SELECT id, relevance_note FROM tenders WHERE is_relevant IS FALSE").fetchall())
    assert "troppo vecchio" in notes[old] and tedx not in notes
    # utente 2026-12-14: le gare TED (di solito sopra soglia) restano nella ricerca, da verificare
    note = aconn.execute("SELECT relevance_note FROM tenders WHERE id = %s AND is_relevant", (tedx,)).fetchone()[0]
    assert "verificare se e ancora aperto" in note


def test_signed_pdf_p7m_and_docx_are_read():
    import io as _io
    import zipfile
    from t85 import documents as docs
    pdf = (FIX / "lettera_invito.pdf").read_bytes()
    p7m = b"\x30\x80\x06\x09*\x86H\x86\xf7\r\x01\x07\x02" + b"\x00" * 40 + pdf + b"\x00" * 300
    assert any("2027" in p for p in docs.extract_pages(p7m, "application/octet-stream", "https://s.it/invito.pdf.p7m"))
    buf = _io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", "<w:document><w:body><w:p><w:r><w:t>Offerte entro il 20/01/2027 "
                                        "ore 12:00</w:t></w:r></w:p></w:body></w:document>")
    pages = docs.extract_pages(buf.getvalue(), "application/octet-stream", "https://s.it/avviso.docx")
    assert "Offerte entro il 20/01/2027" in pages[0]
