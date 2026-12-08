-- Stato persistente dello scheduler (FASE 4).
BEGIN;
SET search_path = t85, public;

CREATE TABLE scheduled_jobs (
    name                 text PRIMARY KEY CHECK (name ~ '^[a-z0-9_]+$'),
    agent_code           text NOT NULL CHECK (agent_code ~ '^A[0-8]$'),
    cron                 text NOT NULL,
    next_fire_at         timestamptz NOT NULL,
    last_fire_at         timestamptz,
    last_finished_at     timestamptz,
    last_status          run_status,
    consecutive_failures integer NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    suspended            boolean NOT NULL DEFAULT false,
    suspended_reason     text,
    state                jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at           timestamptz NOT NULL DEFAULT now()
);

GRANT SELECT ON scheduled_jobs TO t85_reader, t85_writer;
GRANT INSERT, UPDATE ON scheduled_jobs TO t85_writer;
GRANT EXECUTE ON FUNCTION archive_closed_tenders(interval), expire_past_deadlines(timestamptz) TO t85_writer;

-- Promozione ad "aperta" (sez. 7): solo con stazione appaltante, oggetto, scadenza futura verificata,
-- modalita di partecipazione nota e pertinenza confermata.
CREATE FUNCTION promote_verified_tenders(at_time timestamptz DEFAULT now())
RETURNS integer LANGUAGE plpgsql AS $$
DECLARE n integer;
BEGIN
    WITH upd AS (
        UPDATE tenders SET status = 'aperta', status_reason = 'requisiti verificati'
        WHERE status = 'da_verificare'
          AND is_relevant IS TRUE
          AND deadline_verified
          AND deadline_at > at_time
          AND participation <> 'non_indicata'
          AND length(btrim(title)) > 0
        RETURNING id
    ), ev AS (
        INSERT INTO tender_events (tender_id, event_type, new_values, note)
        SELECT id, 'verified', '{"status":"aperta"}'::jsonb, 'promote_verified_tenders' FROM upd
    )
    SELECT count(*) INTO n FROM upd;
    RETURN n;
END $$;
GRANT EXECUTE ON FUNCTION promote_verified_tenders(timestamptz) TO t85_writer;

INSERT INTO schema_migrations (version) VALUES ('005_scheduler');
COMMIT;
