"""Test dei connettori e del client HTTP (senza rete: trasporto simulato)."""
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from t85.connectors import mim, pvl, schools, ted
from t85.http import AuthRequired, CaptchaDetected, PoliteClient, RobotsDenied, AccessError
from t85.matching import match

FIX = Path(__file__).parent / "fixtures"


def fixture(name):
    return (FIX / name).read_text(encoding="utf-8")


def make_client(routes: dict, robots: str = "User-agent: *\nAllow: /\n", **kw):
    calls = []

    def handler(request: httpx.Request):
        calls.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text=robots)
        for prefix, resp in routes.items():
            if str(request.url).startswith(prefix):
                return resp(request) if callable(resp) else resp
        return httpx.Response(404)

    sleeps = []
    t = {"now": 0.0}

    def sleep(s):
        sleeps.append(s)
        t["now"] += s

    client = PoliteClient(transport=httpx.MockTransport(handler), sleep=sleep, clock=lambda: t["now"], **kw)
    return client, calls, sleeps


# -- client HTTP --------------------------------------------------------------

def test_robots_denied_blocks_request():
    client, calls, _ = make_client({}, robots="User-agent: *\nDisallow: /esop/\n")
    with pytest.raises(RobotsDenied):
        client.get("https://example.it/esop/guest/x")
    assert all(c.endswith("/robots.txt") for c in calls)


def test_crawl_delay_is_respected():
    client, _, sleeps = make_client({"https://nuvola.example/": httpx.Response(200, text="ok")},
                                    robots="User-agent: *\nCrawl-delay: 4\n", min_interval=1)
    client.get("https://nuvola.example/a")
    client.get("https://nuvola.example/b")
    assert sleeps and max(sleeps) == pytest.approx(4)


def test_captcha_and_auth_stop_the_agent():
    client, _, _ = make_client({
        "https://a.it/c": httpx.Response(200, html='<div class="g-recaptcha"></div>'),
        "https://a.it/p": httpx.Response(401),
    })
    with pytest.raises(CaptchaDetected):
        client.get("https://a.it/c")
    with pytest.raises(AuthRequired):
        client.get("https://a.it/p")


def test_only_https():
    client, _, _ = make_client({})
    with pytest.raises(AccessError):
        client.get("http://a.it/")


# -- PVL ------------------------------------------------------------------------

def test_pvl_parse_bando_mepa():
    item = json.loads(fixture("pvl_page.json"))["content"][0]
    c = pvl.parse_item(item, "https://pubblicitalegale.anticorruzione.it/api/v0/x")
    assert c["notice_type"] == "bando"
    assert c["authority"]["fiscal_code"] == "83006860155"
    assert c["participation"] == "mepa"
    assert c["deadline_at"] == "2027-01-04T23:59:00+01:00"   # ANAC: ora italiana con suffisso Z
    assert c["deadline_structured"] is True
    assert c["estimated_value"] == 26550.0
    assert c["cpv_codes"] == ["63516000"]
    assert [lot["cig"] for lot in c["lots"]] == ["BE0D9BB2FA", "BE0D9BC3CD"]
    assert c["municipality"] == "Cesano Maderno" and c["region"] is None


def test_pvl_parse_indagine_with_province():
    item = json.loads(fixture("pvl_page.json"))["content"][1]
    c = pvl.parse_item(item, "https://pubblicitalegale.anticorruzione.it/api/v0/x")
    assert c["notice_type"] == "indagine_mercato"
    assert (c["province"], c["region"]) == ("BS", "LOM")
    assert c["cpv_codes"] == ["60172000"]


def test_pvl_obscured_skipped_and_schema_change_detected():
    items = json.loads(fixture("pvl_page.json"))["content"]
    assert pvl.parse_item(items[3], "https://x") is None
    with pytest.raises(pvl.SchemaChanged):
        pvl.parse_item({"tipologia": "BANDI"}, "https://x")


def test_pvl_fetch_filters_territory_and_paginates():
    page = json.loads(fixture("pvl_page.json"))

    def respond(request):
        q = parse_qs(urlsplit(str(request.url)).query)
        assert q["dataPubblicazioneStart"] == ["05/12/2026"]
        return httpx.Response(200, json=page if q["page"] == ["0"] else {"content": [], "count": 4})

    client, calls, _ = make_client({pvl.ENDPOINT: respond})
    cands = list(pvl.fetch(client, now=datetime(2026, 12, 8, tzinfo=timezone.utc), prefixes=["6351"],
                           province_for_municipality=lambda m: "MB" if m == "Cesano Maderno" else None))
    regions = sorted((c["notice_type"], c["region"]) for c in cands)
    assert regions == [("bando", "LOM"), ("esito", "VEN"), ("indagine_mercato", "LOM")]
    assert sum(1 for c in calls if "avvisi-full-text" in c) == 1  # count=4 < pageSize: una sola pagina


# -- TED ------------------------------------------------------------------------

def test_ted_parse_and_filter():
    data = json.loads(fixture("ted_response.json"))
    client, _, _ = make_client({ted.ENDPOINT: httpx.Response(200, json=data)})
    cands = list(ted.fetch(client, now=datetime(2026, 12, 8, tzinfo=timezone.utc)))
    assert len(cands) == 1
    c = cands[0]
    assert c["region"] == "FVG" and c["external_id"] == "700001-2026"
    assert c["authority"]["name"] == "Istituto di prova Udine"
    assert c["cpv_codes"] == ["63510000", "63516000"]
    assert c["deadline_at"].startswith("2027-01-20")


def test_ted_query():
    q = ted.build_query(datetime(2026, 12, 1), ["63516000"], ["ITH4"])
    assert q.startswith("classification-cpv IN (63516000) AND place-of-performance IN (ITH4)")
    assert "publication-date>=20261201" in q


# -- MIM ------------------------------------------------------------------------

def test_mim_parse_requires_columns():
    rows = mim.parse(fixture("mim_sample.csv"))
    assert len(rows) == 4
    with pytest.raises(mim.SchemaChanged):
        mim.parse("A,B\n1,2\n")


def test_mim_dataset_url():
    assert mim.dataset_url("statali", "202627", "20260901").endswith("SCUANAGRAFESTAT20262720260901.csv")


# -- Scuole ---------------------------------------------------------------------

def test_discover_nuvola_and_drupal():
    p = schools.discover(fixture("home_nuvola.html"), "https://www.scuola-prova.edu.it/")
    assert p.vendor == "madisoft_nuvola"
    assert p.albo_url == schools.nuvola_board_url("UDIC000001", 1)
    assert p.trasparenza_url == schools.nuvola_board_url("UDIC000001", 3)
    d = schools.discover(fixture("home_drupal.html"), "https://einaudi.example.edu.it/")
    assert d.vendor == "drupal"
    assert d.albo_url == "https://einaudi.example.edu.it/albo-pretorio"
    assert d.trasparenza_url == "https://einaudi.example.edu.it/amministrazione-trasparente"


def test_parse_board_and_keyword_filter():
    url = schools.nuvola_board_url("UDIC000001", 1)
    entries = schools.parse_board(fixture("nuvola_board.html"), url)
    assert len(entries) == 4
    assert entries[0].url == "https://nuvola.madisoft.it/bacheca-digitale/7001/documento/UDIC000001"
    assert entries[0].published == datetime(2026, 12, 3)
    school = {"name": "IC DI PROVA UDINE", "mechanographic_code": "UDIC000001", "region": "FVG", "province": "UD"}
    cands = [schools.entry_to_candidate(e, school) for e in entries]
    kept = [c for c in cands if c]
    assert [c["title"][:25] for c in kept] == ["Avviso di indagine di mer", "Richiesta preventivi nole"]
    assert kept[0]["notice_type"] == "indagine_mercato"


def test_crawl_school_collects_documents():
    board = schools.nuvola_board_url("UDIC000001", 1)
    client, calls, _ = make_client({
        board: httpx.Response(200, html=fixture("nuvola_board.html")),
        "https://nuvola.madisoft.it/bacheca-digitale/700": httpx.Response(200, html=fixture("nuvola_detail.html")),
    })
    school = {"name": "IC DI PROVA UDINE", "mechanographic_code": "UDIC000001", "region": "FVG", "province": "UD",
              "albo_url": board}
    cands = list(schools.crawl_school(client, school))
    assert len(cands) == 2
    assert len(cands[0]["documents"]) == 2
    assert all("/login" not in d["url"] for d in cands[0]["documents"])


def test_keyword_matching_beyond_viaggio_istruzione():
    assert match("Stage linguistico a Dublino classi quarte").categories == ("stage_linguistico",)
    assert match("Mobilità Erasmus+ KA121 Finlandia").relevant
    assert match("Settimana bianca febbraio 2027").relevant
    assert not match("Servizio di trasporto scolastico quotidiano casa-scuola noleggio pullman").relevant
    assert not match("Contratto collaboratore scolastico").relevant


def test_unreachable_robots_stops_without_requesting():
    from t85.http import SourceUnreachable

    def handler(request):
        raise httpx.ConnectError("rete assente")

    client = PoliteClient(transport=httpx.MockTransport(handler), sleep=lambda s: None)
    with pytest.raises(SourceUnreachable):
        client.get("https://pubblicitalegale.anticorruzione.it/api/v0/x")
