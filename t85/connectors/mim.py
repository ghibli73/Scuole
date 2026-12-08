"""A4 – Anagrafe scuole MIM (open data, IODL 2.0).

Colonne attese (tracciato MIM, verificato sui dataset derivati del Comune di Milano):
ANNOSCOLASTICO, CODICESCUOLA, AREAGEOGRAFICA, REGIONE, PROVINCIA, CODICEISTITUTORIFERIMENTO,
DENOMINAZIONEISTITUTORIFERIMENTO, DENOMINAZIONESCUOLA, INDIRIZZOSCUOLA, CODICECOMUNESCUOLA,
DESCRIZIONECOMUNE, DESCRIZIONECARATTERISTICASCUOLA, DESCRIZIONETIPOLOGIAGRADOISTRUZIONESCUOLA,
INDICAZIONESEDEDIRETTIVO, INDICAZIONESEDEOMNICOMPRENSIVO, INDIRIZZOEMAILSCUOLA, INDIRIZZOPECSCUOLA,
SITOWEBSCUOLA.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass

from psycopg import Connection

from t85.normalize import norm_text, province_from_name

BASE = "https://dati.istruzione.it/opendata/opendata/catalogo/elements1/"
DATASETS = {"statali": "SCUANAGRAFESTAT", "paritarie": "SCUANAGRAFEPAR"}
REQUIRED = {"CODICESCUOLA", "REGIONE", "PROVINCIA", "DENOMINAZIONESCUOLA", "DESCRIZIONECOMUNE"}


class SchemaChanged(Exception):
    pass


def dataset_url(kind: str, school_year: str, snapshot: str) -> str:
    """Es. dataset_url('statali', '202627', '20260901')."""
    return f"{BASE}{DATASETS[kind]}{school_year}{snapshot}.csv"


def region_code(name: str) -> str | None:
    n = norm_text(name)
    if n.startswith("friuli"):
        return "FVG"
    if n == "veneto":
        return "VEN"
    if n == "lombardia":
        return "LOM"
    return None


def _website(url: str | None) -> str | None:
    if not url or norm_text(url) in ("", "non disponibile", "nd"):
        return None
    u = url.strip()
    if not u.lower().startswith(("http://", "https://")):
        u = "https://" + u.lstrip("/")
    return u.replace("http://", "https://", 1)


@dataclass
class LoadStats:
    rows: int = 0
    in_scope: int = 0
    institutes: int = 0
    municipalities: int = 0


def parse(text: str) -> list[dict]:
    sample = text[:5000]
    dialect = csv.Sniffer().sniff(sample, delimiters=",;")
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    header = {h.strip().upper() for h in (reader.fieldnames or [])}
    missing = REQUIRED - header
    if missing:
        raise SchemaChanged(f"colonne mancanti: {sorted(missing)}")
    return [{k.strip().upper(): (v or "").strip() for k, v in row.items() if k} for row in reader]


def load(conn: Connection, rows: list[dict], *, state_schools: bool, school_year: str) -> LoadStats:
    """Carica istituti (sede di riferimento) e comuni delle regioni pilota."""
    stats = LoadStats(rows=len(rows))
    conn.execute("SET search_path = t85, public")
    seen_inst: set[str] = set()
    with conn.transaction():
        for r in rows:
            region = region_code(r.get("REGIONE", ""))
            if region is None:
                continue
            stats.in_scope += 1
            sigla, _ = province_from_name(r.get("PROVINCIA"))
            comune = r.get("DESCRIZIONECOMUNE", "").title()
            if sigla and comune:
                cur = conn.execute(
                    """INSERT INTO municipalities (name_norm, name, province, region, istat_code)
                       VALUES (%s, %s, %s, %s, %s) ON CONFLICT (name_norm) DO NOTHING""",
                    (norm_text(comune), comune, sigla, region, (r.get("CODICECOMUNESCUOLA") or None)))
                stats.municipalities += cur.rowcount
            inst_code = r.get("CODICEISTITUTORIFERIMENTO") or r["CODICESCUOLA"]
            is_seat = r["CODICESCUOLA"] == inst_code or r.get("INDICAZIONESEDEDIRETTIVO", "").upper() == "SI"
            if not is_seat or inst_code in seen_inst or len(inst_code) != 10:
                continue
            seen_inst.add(inst_code)
            name = r.get("DENOMINAZIONEISTITUTORIFERIMENTO") or r["DENOMINAZIONESCUOLA"]
            conn.execute(
                """INSERT INTO schools (mechanographic_code, name, school_type, is_state_school, region, province,
                       municipality, municipality_istat, address, website, email, pec, mim_school_year, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, NULL, %s, %s, %s, %s, %s, now())
                   ON CONFLICT (mechanographic_code) DO UPDATE SET
                       name = EXCLUDED.name, school_type = EXCLUDED.school_type, region = EXCLUDED.region,
                       province = EXCLUDED.province, municipality = EXCLUDED.municipality,
                       address = EXCLUDED.address, website = COALESCE(EXCLUDED.website, schools.website),
                       email = EXCLUDED.email, pec = EXCLUDED.pec, mim_school_year = EXCLUDED.mim_school_year,
                       updated_at = now()""",
                (inst_code, name, r.get("DESCRIZIONETIPOLOGIAGRADOISTRUZIONESCUOLA") or None, state_schools,
                 region, sigla, comune, r.get("INDIRIZZOSCUOLA") or None, _website(r.get("SITOWEBSCUOLA")),
                 r.get("INDIRIZZOEMAILSCUOLA") or None, r.get("INDIRIZZOPECSCUOLA") or None, school_year))
            stats.institutes += 1
    return stats
