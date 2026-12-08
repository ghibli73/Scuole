-- FASE 7: esito leggibile dell'ultimo tentativo sul sito di una scuola (collaudo dal vivo 2026-12-08).
BEGIN;
SET search_path = t85, public;

ALTER TABLE schools
    ADD COLUMN crawl_note text,
    ADD COLUMN crawl_failures smallint NOT NULL DEFAULT 0 CHECK (crawl_failures >= 0);

INSERT INTO schema_migrations (version) VALUES ('008_crawl_notes');
COMMIT;
