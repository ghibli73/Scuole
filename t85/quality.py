"""A8: rapporto di qualita del sistema (FASE 7). Solo letture, nessuna scrittura."""
from __future__ import annotations

from zoneinfo import ZoneInfo

from psycopg import Connection

ROME = ZoneInfo("Europe/Rome")


def report(conn: Connection) -> dict:
    q = conn.execute
    out: dict = {}
    out["gare_per_fonte"] = q(
        """SELECT s.code, count(*) FILTER (WHERE t.is_relevant AND t.status = 'aperta') AS aperte,
                  count(*) FILTER (WHERE t.is_relevant AND t.status = 'da_verificare') AS da_verificare,
                  count(*) FILTER (WHERE t.is_relevant IS FALSE) AS escluse,
                  count(*) FILTER (WHERE t.is_relevant IS NULL) AS non_classificate,
                  count(*) AS totale
           FROM t85.tenders t JOIN t85.sources s ON s.id = t.primary_source_id
           WHERE t.status IN ('da_verificare','aperta','sospesa') GROUP BY s.code ORDER BY s.code""").fetchall()
    out["scuole"] = q(
        """SELECT region::text,
                  count(*) AS istituti,
                  count(*) FILTER (WHERE last_crawled_at IS NOT NULL) AS visitati,
                  count(*) FILTER (WHERE crawl_allowed AND (albo_url IS NOT NULL OR trasparenza_url IS NOT NULL))
                      AS albo_leggibile,
                  count(*) FILTER (WHERE crawl_allowed IS FALSE) AS non_leggibili
           FROM t85.schools GROUP BY region ORDER BY region""").fetchall()
    out["motivi_scuole_non_leggibili"] = q(
        """SELECT coalesce(split_part(crawl_note, ':', 1), '-') AS motivo, count(*) FROM t85.schools
           WHERE last_crawled_at IS NOT NULL AND (crawl_allowed IS NOT TRUE OR crawl_note <> 'ok')
           GROUP BY 1 ORDER BY 2 DESC LIMIT 10""").fetchall()
    out["portali"] = q(
        """SELECT coalesce(portal_vendor, '-'), count(*) FROM t85.schools WHERE crawl_allowed
           GROUP BY 1 ORDER BY 2 DESC""").fetchall()
    out["documenti"] = q("SELECT extraction_status, count(*) FROM t85.documents GROUP BY 1 ORDER BY 1").fetchall()
    out["scadenze_lette_dai_documenti"] = q(
        "SELECT count(*) FROM t85.documents WHERE analysis->'fields' ? 'deadline_at'").fetchone()[0]
    out["ultimi_lavori"] = q(
        """SELECT DISTINCT ON (job_name) job_name, status::text, finished_at, items_seen, items_new, error_count
           FROM t85.monitoring_runs ORDER BY job_name, started_at DESC""").fetchall()
    out["allerte_aperte"] = q(
        """SELECT kind::text, count(*) FROM t85.alerts WHERE acknowledged_at IS NULL GROUP BY 1 ORDER BY 1"""
    ).fetchall()
    out["email"] = q("""SELECT sent_at, status, tenders, detail FROM t85.notifications_sent
                        ORDER BY sent_at DESC LIMIT 3""").fetchall()
    return out


def as_text(r: dict) -> str:
    lines = ["GARE ATTIVE PER FONTE (aperte / da verificare / escluse / non classificate / totale)"]
    lines += [f"  {c:16} {a:4} {d:4} {e:4} {n:4} {t:5}" for c, a, d, e, n, t in r["gare_per_fonte"]] or ["  nessuna"]
    lines += ["", "SCUOLE (istituti / visitati / albo leggibile / non leggibili)"]
    lines += [f"  {reg:4} {i:6} {v:6} {ok:6} {no:6}" for reg, i, v, ok, no in r["scuole"]] or ["  anagrafe vuota"]
    if r["motivi_scuole_non_leggibili"]:
        lines += ["", "MOTIVI (siti non leggibili o senza albo)"]
        lines += [f"  {n:5} {m}" for m, n in r["motivi_scuole_non_leggibili"]]
    if r["portali"]:
        lines += ["", "PORTALI LEGGIBILI"] + [f"  {n:5} {p}" for p, n in r["portali"]]
    lines += ["", "DOCUMENTI " + (", ".join(f"{s}: {n}" for s, n in r["documenti"]) or "nessuno")
              + f"; scadenze lette dai documenti: {r['scadenze_lette_dai_documenti']}"]
    lines += ["", "ULTIMA ESECUZIONE DEI LAVORI"]
    lines += [f"  {j:22} {s:8} {f.astimezone(ROME):%d/%m %H:%M} letti {seen} nuovi {new} errori {err}" if f else f"  {j:22} {s}"
              for j, s, f, seen, new, err in r["ultimi_lavori"]]
    lines += ["", "ALLERTE APERTE " + (", ".join(f"{k}: {n}" for k, n in r["allerte_aperte"]) or "nessuna")]
    lines += ["", "EMAIL"] + ([f"  {t.astimezone(ROME):%d/%m %H:%M} {s} gare {n} {d or ''}" for t, s, n, d in r["email"]]
                              or ["  nessun invio"])
    return "\n".join(lines)
