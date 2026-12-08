"""Database Writer: unico componente che scrive le procedure (sez. 4).

Deterministico: stesse richieste nello stesso ordine producono lo stesso stato.
Non usa modelli linguistici. Valida ogni candidato contro lo schema JSON.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import jsonschema
from psycopg import Connection
from psycopg.types.json import Jsonb

from t85.normalize import clean_spaces, fingerprint, parse_iso

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "config" / "schemas" / "tender_candidate.json"
_VALIDATOR = jsonschema.Draft202012Validator(json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))

SOURCE_SCHEME = {"anac_pvl": "PVL_AVVISO", "ted": "TED_PN", "sintel": "SINTEL_ID"}
CLOSING_NOTICES = {"esito", "modifica_contrattuale"}
DOCUMENT_KINDS = {"bando", "disciplinare", "capitolato", "lettera_invito", "avviso", "determina", "allegato",
                  "chiarimento", "rettifica", "esito", "altro"}
TRACKED_FIELDS = ("title", "description", "notice_type", "procedure_type", "published_at", "deadline_at",
                  "deadline_verified", "participation", "participation_url", "estimated_value", "cpv_codes",
                  "region", "province", "municipality", "execution_place")


@dataclass(frozen=True)
class WriteResult:
    action: str          # created | updated | unchanged | closed | closed_keys_recorded | rejected_closed | invalid
    tender_id: str | None = None
    detail: str | None = None


class InvalidCandidate(ValueError):
    pass


def validate(candidate: dict) -> None:
    errors = sorted(_VALIDATOR.iter_errors(candidate), key=lambda e: list(e.path))
    if errors:
        e = errors[0]
        raise InvalidCandidate(f"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}")


def _identifiers(c: dict) -> list[tuple[str, str]]:
    ids: list[tuple[str, str]] = [(i["scheme"], i["value"]) for i in c.get("identifiers", [])]
    scheme = SOURCE_SCHEME.get(c["source_code"])
    if scheme:
        ids.append((scheme, c["external_id"]))
    else:
        ids.append(("URL_SHA256", hashlib.sha256(c["source_url"].encode()).hexdigest()))
    for lot in c.get("lots", []):
        if lot.get("cig"):
            ids.append(("CIG", lot["cig"]))
    out: list[tuple[str, str]] = []
    for item in ids:
        if item not in out:
            out.append(item)
    return out


class DatabaseWriter:
    def __init__(self, conn: Connection):
        self.conn = conn
        self.conn.execute("SET search_path = t85, public")
        self._source_ids: dict[str, int] = {}

    # -- supporto ---------------------------------------------------------

    def source_id(self, code: str) -> int:
        if code not in self._source_ids:
            row = self.conn.execute("SELECT id, enabled FROM sources WHERE code = %s", (code,)).fetchone()
            if row is None:
                raise InvalidCandidate(f"fonte sconosciuta: {code}")
            if not row[1]:
                raise InvalidCandidate(f"fonte disattivata: {code}")
            self._source_ids[code] = row[0]
        return self._source_ids[code]

    def _closed(self, ids: list[tuple[str, str]], fp: str) -> bool:
        keys = ids + [("FINGERPRINT", fp)]
        return self.conn.execute(
            "SELECT EXISTS (SELECT 1 FROM closed_tender_keys k JOIN unnest(%s::text[], %s::text[]) AS u(s, v)"
            " ON k.scheme = u.s AND k.value = u.v)",
            ([s for s, _ in keys], [v for _, v in keys]),
        ).fetchone()[0]

    def _find_existing(self, ids: list[tuple[str, str]], fp: str) -> str | None:
        row = self.conn.execute(
            "SELECT i.tender_id FROM tender_identifiers i JOIN unnest(%s::text[], %s::text[]) AS u(s, v)"
            " ON i.scheme = u.s AND i.value = u.v LIMIT 1",
            ([s for s, _ in ids], [v for _, v in ids]),
        ).fetchone()
        if row:
            return row[0]
        row = self.conn.execute("SELECT id FROM tenders WHERE fingerprint = %s", (fp,)).fetchone()
        return row[0] if row else None

    def _authority(self, c: dict) -> tuple[int, int | None, str | None, str | None]:
        a = c["authority"]
        name = clean_spaces(a["name"])
        cf = a.get("fiscal_code")
        school = None
        if a.get("mechanographic_code"):
            school = self.conn.execute(
                "SELECT id, region::text, province FROM schools WHERE mechanographic_code = %s",
                (a["mechanographic_code"],)).fetchone()
        if school is None and cf:
            school = self.conn.execute(
                "SELECT id, region::text, province FROM schools WHERE fiscal_code = %s ORDER BY id LIMIT 1",
                (cf,)).fetchone()
        school_id, region, province = (school or (None, None, None))
        if cf:
            row = self.conn.execute(
                """INSERT INTO authorities (fiscal_code, name, is_school, school_id, region, province, municipality)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (fiscal_code) DO UPDATE SET
                       school_id = COALESCE(authorities.school_id, EXCLUDED.school_id),
                       is_school = authorities.is_school OR EXCLUDED.is_school,
                       updated_at = now()
                   RETURNING id""",
                (cf, name, school_id is not None, school_id, region or c.get("region"),
                 province or c.get("province"), a.get("municipality")),
            ).fetchone()
            return row[0], school_id, region, province
        row = self.conn.execute(
            "SELECT id FROM authorities WHERE fiscal_code IS NULL AND name = %s AND "
            "COALESCE(municipality, '') = COALESCE(%s, '') LIMIT 1", (name, a.get("municipality"))).fetchone()
        if row:
            return row[0], school_id, region, province
        row = self.conn.execute(
            """INSERT INTO authorities (name, is_school, school_id, region, province, municipality)
               VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
            (name, school_id is not None, school_id, region or c.get("region"), province or c.get("province"),
             a.get("municipality")),
        ).fetchone()
        return row[0], school_id, region, province

    def _event(self, tender_id, event_type, source_id, run_id, old=None, new=None, note=None):
        self.conn.execute(
            "INSERT INTO tender_events (tender_id, event_type, source_id, run_id, old_values, new_values, note)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (tender_id, event_type, source_id, run_id, Jsonb(old) if old else None,
             Jsonb(new) if new else None, note))

    # -- ingresso principale ---------------------------------------------

    def submit(self, c: dict, run_id: int | None = None) -> WriteResult:
        try:
            validate(c)
            src = self.source_id(c["source_code"])
        except InvalidCandidate as exc:
            return WriteResult("invalid", detail=str(exc))

        ids = _identifiers(c)
        deadline = parse_iso(c.get("deadline_at"))
        authority_key = c["authority"].get("fiscal_code") or c["authority"]["name"]
        fp = fingerprint(authority_key, c["title"], deadline)

        with self.conn.transaction():
            if self._closed(ids, fp):
                return WriteResult("rejected_closed", detail="identificativo di procedura chiusa")

            existing = self._find_existing(ids, fp)
            notice = c.get("notice_type", "altro")

            if notice in CLOSING_NOTICES:
                return self._close(existing, ids, notice, src, run_id)

            authority_id, school_id, a_region, a_province = self._authority(c)
            values = {
                "title": clean_spaces(c["title"]),
                "description": clean_spaces(c.get("description")),
                "notice_type": notice,
                "procedure_type": c.get("procedure_type"),
                "published_at": parse_iso(c.get("published_at")),
                "deadline_at": deadline,
                "deadline_verified": bool(c.get("deadline_structured")) and deadline is not None,
                "participation": c.get("participation", "non_indicata"),
                "participation_url": c.get("participation_url"),
                "estimated_value": c.get("estimated_value"),
                "cpv_codes": sorted(set(c.get("cpv_codes", []))),
                "region": c.get("region") or a_region,
                "province": c.get("province") or a_province,
                "municipality": c.get("municipality") or c["authority"].get("municipality"),
                "execution_place": c.get("execution_place"),
            }

            if existing is None:
                tender_id = self.conn.execute(
                    """INSERT INTO tenders (fingerprint, authority_id, school_id, primary_source_id,
                           primary_source_url, last_verified_at, title, description, notice_type,
                           procedure_type, published_at, deadline_at, deadline_verified, participation,
                           participation_url, estimated_value, cpv_codes, region, province, municipality,
                           execution_place)
                       VALUES (%s, %s, %s, %s, %s, now(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                               %s, %s, %s, %s)
                       RETURNING id""",
                    (fp, authority_id, school_id, src, c["source_url"], *values.values()),
                ).fetchone()[0]
                self._event(tender_id, "created", src, run_id, new=_jsonable(values))
                action = "created"
            else:
                tender_id = existing
                old = self.conn.execute(
                    f"SELECT {', '.join(TRACKED_FIELDS)} FROM tenders WHERE id = %s", (tender_id,)).fetchone()
                old_map = dict(zip(TRACKED_FIELDS, old))
                changes = {k: v for k, v in values.items()
                           if v not in (None, [], "non_indicata") and _differs(old_map[k], v)}
                # una scadenza gia verificata (es. da documento citato) non si declassa se resta uguale
                if changes.get("deadline_verified") is False and "deadline_at" not in changes:
                    changes.pop("deadline_verified")
                self.conn.execute("UPDATE tenders SET last_verified_at = now() WHERE id = %s", (tender_id,))
                if changes:
                    sets = ", ".join(f"{k} = %s" for k in changes)
                    self.conn.execute(f"UPDATE tenders SET {sets} WHERE id = %s", (*changes.values(), tender_id))
                    etype = "rectified" if notice == "rettifica" else (
                        "deadline_changed" if set(changes) <= {"deadline_at", "deadline_verified"} else "updated")
                    self._event(tender_id, etype, src, run_id,
                                old=_jsonable({k: old_map[k] for k in changes}), new=_jsonable(changes))
                    action = "updated"
                else:
                    action = "unchanged"

            self._attach(tender_id, c, ids, src, run_id)
            return WriteResult(action, str(tender_id))

    def _close(self, existing, ids, notice, src, run_id) -> WriteResult:
        final = "aggiudicata"
        if existing is not None:
            row = self.conn.execute("SELECT status FROM tenders WHERE id = %s", (existing,)).fetchone()
            if row and row[0] not in ("aggiudicata", "annullata", "revocata", "deserta"):
                self.conn.execute(
                    "UPDATE tenders SET status = %s, status_reason = %s, last_verified_at = now() WHERE id = %s",
                    (final, f"avviso di {notice}", existing))
                self._event(existing, "closed", src, run_id, old={"status": row[0]}, new={"status": final})
            return WriteResult("closed", str(existing))
        # Procedura mai vista: si registrano solo gli identificativi per non inserirla in futuro.
        for scheme, value in ids:
            if scheme == "CIG":
                self.conn.execute(
                    "INSERT INTO closed_tender_keys (scheme, value, final_status) VALUES (%s, %s, %s)"
                    " ON CONFLICT DO NOTHING", (scheme, value, final))
        return WriteResult("closed_keys_recorded")

    def _attach(self, tender_id, c, ids, src, run_id) -> None:
        for scheme, value in ids:
            self.conn.execute(
                "INSERT INTO tender_identifiers (tender_id, scheme, value) VALUES (%s, %s, %s)"
                " ON CONFLICT (scheme, value) DO NOTHING", (tender_id, scheme, value))
        for lot in c.get("lots", []):
            self.conn.execute(
                """INSERT INTO tender_lots (tender_id, lot_number, title, cig, estimated_value, cpv_code, destination)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (tender_id, lot_number) DO UPDATE SET
                       title = EXCLUDED.title, estimated_value = EXCLUDED.estimated_value,
                       cpv_code = COALESCE(EXCLUDED.cpv_code, tender_lots.cpv_code),
                       destination = COALESCE(EXCLUDED.destination, tender_lots.destination)""",
                (tender_id, lot["lot_number"], lot.get("title"), lot.get("cig"), lot.get("estimated_value"),
                 lot.get("cpv_code"), lot.get("destination")))
        self.conn.execute(
            """INSERT INTO tender_sources (tender_id, source_id, external_id, url, raw_sha256)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (source_id, external_id) DO UPDATE SET last_seen_at = now(),
                   raw_sha256 = EXCLUDED.raw_sha256, url = EXCLUDED.url""",
            (tender_id, src, c["external_id"], c["source_url"], c["raw_sha256"]))
        for doc in c.get("documents", []):
            inserted = self.conn.execute(
                """INSERT INTO documents (tender_id, kind, source_url, filename) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (tender_id, source_url) DO NOTHING RETURNING id""",
                (tender_id, doc.get("kind") if doc.get("kind") in DOCUMENT_KINDS else "altro", doc["url"],
                 doc.get("filename"))).fetchone()
            if inserted:
                self._event(tender_id, "document_added", src, run_id, new={"url": doc["url"]})


CLASSIFICATION_SCHEMA = json.loads((SCHEMA_PATH.parent / "classification.json").read_text(encoding="utf-8"))
_CLS_VALIDATOR = jsonschema.Draft202012Validator(CLASSIFICATION_SCHEMA)
SCORE_KEYS = ("relevance", "value", "t85_fit", "time", "completeness", "proximity")


class AnalysisWriter:
    """Scritture deterministiche degli esiti di A6 (documenti) e A7 (classificazione)."""

    def __init__(self, conn: Connection):
        self.conn = conn
        self._dw = DatabaseWriter(conn)

    # -- A7 -----------------------------------------------------------------

    def record_classification(self, out: dict, *, destinations: list[str] | None = None,
                              run_id: int | None = None) -> str:
        """Salva una nuova versione solo se categoria, pertinenza o punteggio cambiano."""
        errors = list(_CLS_VALIDATOR.iter_errors(out))
        if errors:
            raise InvalidCandidate(f"classificazione non valida: {errors[0].message}")
        tid, sc = out["tender_id"], out["score"]
        total = sum(sc[k] for k in SCORE_KEYS)
        with self.conn.transaction():
            last = self.conn.execute(
                """SELECT version, category, is_relevant, score_relevance, score_value, score_t85_fit, score_time,
                          score_completeness, score_proximity, ruleset_version
                   FROM classifications WHERE tender_id = %s ORDER BY version DESC LIMIT 1""", (tid,)).fetchone()
            same = last is not None and (
                str(last[1]) == out["category"] and last[2] == out["is_relevant"]
                and tuple(last[3:9]) == tuple(sc[k] for k in SCORE_KEYS) and last[9] == out["ruleset_version"])
            dests = sorted(set(destinations or []))
            old = self.conn.execute("SELECT category, is_relevant, commercial_score, destinations FROM tenders"
                                    " WHERE id = %s", (tid,)).fetchone()
            note = "; ".join(out["reasons"])[:1000]
            self.conn.execute(
                """UPDATE tenders SET category = %s, is_relevant = %s, commercial_score = %s,
                       destinations = %s, relevance_note = %s WHERE id = %s
                       AND (category IS DISTINCT FROM %s::t85.tender_category OR is_relevant IS DISTINCT FROM %s
                            OR commercial_score IS DISTINCT FROM %s OR destinations <> %s
                            OR relevance_note IS DISTINCT FROM %s)""",
                (out["category"], out["is_relevant"], total, dests, note, tid,
                 out["category"], out["is_relevant"], total, dests, note))
            if same:
                return "unchanged"
            version = (last[0] + 1) if last else 1
            self.conn.execute(
                """INSERT INTO classifications (tender_id, version, classifier, ruleset_version, category,
                       is_relevant, confidence, reasons, score_relevance, score_value, score_t85_fit, score_time,
                       score_completeness, score_proximity, score_explanation)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (tid, version, out["classifier"], out["ruleset_version"], out["category"], out["is_relevant"],
                 out["confidence"], Jsonb(out["reasons"]), *(sc[k] for k in SCORE_KEYS), Jsonb(sc["explanation"])))
            changed_class = old is None or str(old[0]) != out["category"] or old[1] != out["is_relevant"]
            self._dw._event(tid, "classified" if changed_class else "scored", None, run_id,
                            old={"category": str(old[0]) if old and old[0] else None,
                                 "is_relevant": old[1] if old else None,
                                 "score": old[2] if old else None},
                            new={"category": out["category"], "is_relevant": out["is_relevant"], "score": total},
                            note=f"regole {out['ruleset_version']}")
            return "new_version"

    # -- A6 -----------------------------------------------------------------

    def record_document_failure(self, document_id: str, status: str, error: str, *, retry: bool) -> None:
        """status: pending (si riprova), failed, skipped, too_large."""
        self.conn.execute(
            """UPDATE documents SET attempts = attempts + 1, last_error = %s,
                   extraction_status = CASE WHEN %s AND attempts + 1 < 3 THEN 'pending' ELSE %s END,
                   fetched_at = now() WHERE id = %s""",
            (error[:1000], retry, status if status != "pending" else "failed", document_id))

    def apply_document(self, document_id: str, *, mime: str | None, size: int, sha256: str, text: str,
                       fields: dict, run_id: int | None = None) -> list[str]:
        """Registra l'analisi e completa i dati mancanti della procedura.

        I dati gia presenti e verificati non vengono sovrascritti: le differenze tornano come conflitti
        (il chiamante genera un'allerta), come previsto dalle istruzioni di A6.
        """
        analysis = {"document_id": str(document_id), "fields": fields}
        from t85.documents import validate as validate_analysis
        validate_analysis(analysis)
        conflicts: list[str] = []
        with self.conn.transaction():
            row = self.conn.execute(
                """SELECT d.tender_id, t.deadline_at, t.deadline_verified, t.participation, t.participation_url,
                          t.estimated_value, t.destinations, t.published_at
                   FROM documents d JOIN tenders t ON t.id = d.tender_id WHERE d.id = %s""",
                (document_id,)).fetchone()
            if row is None:
                raise InvalidCandidate(f"documento {document_id} inesistente")
            tid, deadline, verified, part, part_url, value, dests, published = row
            dup = self.conn.execute("SELECT 1 FROM documents WHERE tender_id = %s AND sha256 = %s AND id <> %s",
                                    (tid, sha256, document_id)).fetchone()
            self.conn.execute(
                """UPDATE documents SET mime_type = %s, size_bytes = %s, sha256 = %s, fetched_at = now(),
                       analyzed_at = now(), attempts = attempts + 1, last_error = %s,
                       extraction_status = 'ok', text_content = %s, analysis = %s WHERE id = %s""",
                (mime, size, None if dup else sha256, "contenuto identico a un altro documento" if dup else None,
                 text[:400_000], Jsonb(analysis), document_id))
            changes, old = {}, {}
            f = fields
            if "deadline_at" in f:
                doc_dl = parse_iso(f["deadline_at"]["value"])
                if doc_dl and (published is None or doc_dl >= published):
                    if deadline is None or not verified:
                        if deadline != doc_dl or not verified:
                            old.update(deadline_at=deadline, deadline_verified=verified)
                            changes.update(deadline_at=doc_dl, deadline_verified=True)
                    elif abs((doc_dl - deadline).total_seconds()) > 60:
                        conflicts.append(f"scadenza nel documento {doc_dl:%d/%m/%Y %H:%M} diversa da quella "
                                         f"della fonte {deadline:%d/%m/%Y %H:%M}: \"{f['deadline_at']['quote']}\"")
            if "participation" in f and part == "non_indicata":
                old["participation"] = part
                changes["participation"] = f["participation"]["value"]
            if "participation_address" in f and not part_url:
                changes["participation_url"] = "mailto:" + f["participation_address"]["value"]
            if "estimated_value" in f and value is None:
                old["estimated_value"] = None
                changes["estimated_value"] = f["estimated_value"]["value"]
            if "destinations" in f:
                merged = sorted(set(dests or []) | set(f["destinations"]["value"]))
                if merged != sorted(dests or []):
                    old["destinations"] = dests
                    changes["destinations"] = merged
            if changes:
                sets = ", ".join(f"{k} = %s" for k in changes)
                self.conn.execute(f"UPDATE tenders SET {sets} WHERE id = %s", (*changes.values(), tid))
                etype = "deadline_changed" if set(changes) <= {"deadline_at", "deadline_verified"} else "updated"
                quotes = {k: f[k]["quote"] for k in f if k in ("deadline_at", "participation", "estimated_value")}
                self._dw._event(tid, etype, None, run_id, old=_jsonable(old), new=_jsonable(changes),
                                note=("da documento: " + json.dumps(quotes, ensure_ascii=False))[:2000])
            if "cig" in f:
                self.conn.execute("INSERT INTO tender_identifiers (tender_id, scheme, value) VALUES (%s, 'CIG', %s)"
                                  " ON CONFLICT (scheme, value) DO NOTHING", (tid, f["cig"]["value"]))
            if "is_revocation" in f:
                conflicts.append(f"il documento indica una revoca o un annullamento: \"{f['is_revocation']['quote']}\"")
        return conflicts


def _differs(old, new) -> bool:
    if isinstance(old, list) and isinstance(new, list):
        return sorted(old) != sorted(new)
    if old is None:
        return True
    try:
        return float(old) != float(new) if isinstance(new, (int, float)) and not isinstance(new, bool) else old != new
    except (TypeError, ValueError):
        return old != new


def _jsonable(d: dict) -> dict:
    out = {}
    for k, v in d.items():
        if hasattr(v, "isoformat"):
            out[k] = v.isoformat()
        elif v is not None and not isinstance(v, (str, int, float, bool, list, dict)):
            out[k] = str(v)
        else:
            out[k] = v
    return out
