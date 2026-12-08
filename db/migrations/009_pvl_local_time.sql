-- ANAC PVL scrive l'ora italiana con il suffisso Z: le scadenze gia salvate erano un'ora avanti
-- (23:59 diventava 00:59 del giorno dopo). Si reinterpretano in ora italiana.
BEGIN;
UPDATE t85.tenders t SET deadline_at = (t.deadline_at AT TIME ZONE 'UTC') AT TIME ZONE 'Europe/Rome'
WHERE t.deadline_at IS NOT NULL
  AND t.primary_source_id = (SELECT id FROM t85.sources WHERE code = 'anac_pvl');

-- I conflitti documento/fonte nati da questo errore (differenza di un'ora esatta) non sono rettifiche vere.
UPDATE t85.alerts SET acknowledged_at = now()
WHERE kind = 'rettifica' AND acknowledged_at IS NULL AND dedup_key LIKE 'doc_conflict:%'
  AND tender_id IN (SELECT id FROM t85.tenders
                    WHERE primary_source_id = (SELECT id FROM t85.sources WHERE code = 'anac_pvl'));
INSERT INTO t85.schema_migrations (version) VALUES ('009_pvl_local_time');
COMMIT;
