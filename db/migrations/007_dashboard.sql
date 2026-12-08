-- FASE 6: valutazioni delle colleghe dalla dashboard e invio dell'email giornaliera.
BEGIN;
SET search_path = t85, public;

-- "La seguo" / "Scarta": scelta commerciale, separata dai dati della procedura (che restano del Database Writer).
CREATE TABLE tender_feedback (
    tender_id   uuid PRIMARY KEY REFERENCES tenders(id) ON DELETE CASCADE,
    decision    text NOT NULL CHECK (decision IN ('seguo', 'scartata')),
    decided_by  text CHECK (decided_by IS NULL OR length(decided_by) <= 80),
    note        text CHECK (note IS NULL OR length(note) <= 2000),
    decided_at  timestamptz NOT NULL DEFAULT now()
);

-- Registro degli invii email (riepilogo giornaliero).
CREATE TABLE notifications_sent (
    id          bigserial PRIMARY KEY,
    kind        text NOT NULL CHECK (kind IN ('riepilogo_giornaliero')),
    recipients  integer NOT NULL CHECK (recipients >= 0),
    tenders     integer NOT NULL DEFAULT 0,
    alerts      integer NOT NULL DEFAULT 0,
    sent_at     timestamptz NOT NULL DEFAULT now(),
    status      text NOT NULL CHECK (status IN ('inviata', 'saltata', 'errore')),
    detail      text
);

GRANT SELECT ON tender_feedback, notifications_sent TO t85_reader, t85_writer;
GRANT INSERT, UPDATE, DELETE ON tender_feedback TO t85_writer;
GRANT INSERT ON notifications_sent TO t85_writer;
GRANT USAGE ON SEQUENCE notifications_sent_id_seq TO t85_writer;

INSERT INTO schema_migrations (version) VALUES ('007_dashboard');
COMMIT;
