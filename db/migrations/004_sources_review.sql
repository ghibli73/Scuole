-- Revisione fonti FASE 3 (2026-12-08).
BEGIN;
SET search_path = t85, public;

-- La ricerca pubblica Sintel elenca solo le gare di ARIA S.p.A. ("I nostri Bandi di gara"),
-- non quelle delle scuole: non utile per T85. Le gare delle scuole lombarde arrivano da PVL.
UPDATE sources SET enabled = false,
    terms_notes = 'Pagina pubblica con le sole gare ARIA S.p.A. (verificato 2026-12-08): non pertinente per le scuole.'
WHERE code = 'sintel';

INSERT INTO schema_migrations (version) VALUES ('004_sources_review');
COMMIT;
