-- FASE 5: analisi documenti (A6) e classificazione (A7).
BEGIN;
SET search_path = t85, public;

ALTER TABLE documents
    ADD COLUMN attempts    smallint NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    ADD COLUMN last_error  text,
    ADD COLUMN analyzed_at timestamptz;

-- Motivo leggibile della pertinenza, mostrato in dashboard ed email.
ALTER TABLE tenders ADD COLUMN relevance_note text;

CREATE INDEX documents_pending_idx ON documents (extraction_status) WHERE extraction_status = 'pending';

INSERT INTO schema_migrations (version) VALUES ('006_analysis');
COMMIT;
