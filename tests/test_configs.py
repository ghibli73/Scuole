"""Validazione delle configurazioni di agenti, ricerca, punteggio e pianificazione."""
import json
import re
from pathlib import Path

import jsonschema
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config"
AGENT_FILES = sorted((CONFIG / "agents").glob("A*.yaml"))
SEED_SQL = (ROOT / "db" / "migrations" / "002_seed_sources.sql").read_text(encoding="utf-8")
SEEDED_SOURCES = set(re.findall(r"^\s*\('([a-z0-9_]+)',", SEED_SQL, flags=re.M))


def load(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_nine_agents_present():
    codes = sorted(load(p)["code"] for p in AGENT_FILES)
    assert codes == [f"A{i}" for i in range(9)]


@pytest.mark.parametrize("path", AGENT_FILES, ids=lambda p: p.stem)
def test_agent_config_valid(path):
    schema = json.loads((CONFIG / "agent.schema.json").read_text())
    cfg = load(path)
    jsonschema.validate(cfg, schema)
    assert path.stem.startswith(cfg["code"])
    assert (CONFIG / cfg["output_schema"]).is_file(), cfg["output_schema"]
    assert set(cfg["authorized_sources"]) <= SEEDED_SOURCES


@pytest.mark.parametrize("path", sorted((CONFIG / "schemas").glob("*.json")), ids=lambda p: p.stem)
def test_output_schemas_are_valid_json_schema(path):
    jsonschema.Draft202012Validator.check_schema(json.loads(path.read_text()))


def test_no_agent_writes_directly():
    for p in AGENT_FILES:
        tools = load(p)["authorized_tools"]
        assert "write_db" not in tools


def test_scoring_maxima_sum_to_100():
    sc = load(CONFIG / "scoring.yaml")
    maxima = {k: v["max"] for k, v in sc["components"].items()}
    assert maxima == {"relevance": 30, "value": 20, "t85_fit": 20, "time": 15,
                      "completeness": 10, "proximity": 5}
    assert sum(maxima.values()) == 100


def test_cpv_codes_well_formed():
    cpv = load(CONFIG / "search" / "cpv.yaml")
    for entry in cpv["primary"] + cpv["secondary"]:
        assert re.fullmatch(r"\d{8}", entry["code"])
    for prefix in cpv["pvl_prefixes"]:
        assert re.fullmatch(r"\d{3,8}", prefix)


def test_keywords_go_beyond_viaggio_istruzione():
    kw = load(CONFIG / "search" / "keywords.yaml")
    assert len(kw["categories"]) >= 8
    assert sum(len(v) for v in kw["categories"].values()) >= 50


def test_schedule_matches_requirements():
    jobs = {j["name"]: j for j in load(CONFIG / "schedule.yaml")["jobs"]}
    assert jobs["anac_pvl_scan"]["cron"].split()[1] == "*/4"
    assert jobs["ted_scan"]["cron"].split()[1] == "*/4"
    assert jobs["consip_watch"]["cron"].split()[1] == "*/8"
    assert jobs["deadline_check"]["cron"].split()[1] == "*/4"
    assert jobs["schools_crawl"]["cron"].split()[2:] == ["*", "*", "*"]
    assert jobs["regional_scan"]["cron"].split()[2:] == ["*", "*", "*"]
    assert "expiring_72h_check" in jobs
    for j in jobs.values():
        assert j["source"] is None or j["source"] in SEEDED_SOURCES
