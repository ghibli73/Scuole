-- Fonti verificate in FASE 1 (2026-12-07). Le fonti con robots.txt che vieta
-- l'accesso automatico o che richiedono autenticazione sono registrate ma disattivate.
BEGIN;
SET search_path = t85, public;

INSERT INTO sources (code, name, kind, agent_code, base_url, requires_auth, robots_allowed, robots_checked_at, enabled, terms_notes) VALUES
 ('anac_pvl', 'ANAC – Piattaforma Pubblicità a Valore Legale', 'anac_pvl', 'A1',
  'https://pubblicitalegale.anticorruzione.it/', false, true, '2026-12-07', true,
  'Endpoint JSON del portale pubblico /api/v0/avvisi-full-text-specializzata, non documentato. Nessun termine d''uso pubblicato. Ritmo prudente.'),
 ('anac_opendata', 'ANAC – Open data BDNCP', 'anac_opendata', 'A1',
  'https://dati.anticorruzione.it/opendata', false, NULL, NULL, false,
  'CC BY 4.0, aggiornamento mensile. Il WAF ha respinto le letture automatiche in FASE 1: da riverificare dal server.'),
 ('ted', 'TED – Search API v3', 'ted', 'A2',
  'https://api.ted.europa.eu/v3/notices/search', false, true, '2026-12-07', true,
  'API pubblica senza autenticazione. Fair usage: 700 richieste/minuto. Pubblicazione giornaliera lun-ven.'),
 ('consip_aq_viaggi', 'Consip – AQ Viaggi di istruzione ID 2919 (pagina informativa)', 'consip', 'A3',
  'https://www.consip.it/bandi/aq-viaggi-di-istruzione-id-2919', false, true, '2026-12-08', true,
  'Solo monitoraggio informativo dello stato dell''accordo quadro (lotti, massimali, proroghe).'),
 ('mepa_vetrina', 'Acquisti in Rete PA – vetrina bandi e RdO', 'consip', 'A3',
  'https://www.acquistinretepa.it/', false, false, '2026-12-07', false,
  'robots.txt vieta l''accesso automatico.'),
 ('mim_anagrafe', 'MIM – Anagrafe scuole statali e paritarie', 'mim_opendata', 'A4',
  'https://dati.istruzione.it/opendata/', false, true, '2026-12-07', true,
  'Licenza IODL 2.0. Aggiornamento annuale (01/09).'),
 ('school_portals', 'Siti, albi online e Amministrazione trasparente delle scuole', 'school_albo', 'A4',
  'https://nuvola.madisoft.it/', false, true, '2026-12-08', true,
  'Fonte composita: robots.txt verificato dominio per dominio (schools.crawl_allowed). Nuvola: Crawl-delay 4.'),
 ('sintel', 'ARIA – Sintel Lombardia, ricerca pubblica', 'regional_platform', 'A5',
  'https://www.sintel.regione.lombardia.it/eprocdata/arcaSearch.xhtml', false, true, '2026-12-07', true,
  'Ricerca pubblica senza login.'),
 ('apptel_veneto', 'Regione Veneto – APPTEL', 'regional_platform', 'A5',
  'https://appaltitelematici.regione.veneto.it/PortaleAppalti', false, false, '2026-12-07', false,
  'robots.txt vieta l''accesso automatico.'),
 ('eappalti_fvg', 'eAppaltiFVG – elenco opportunità', 'regional_platform', 'A5',
  'https://eappalti.regione.fvg.it/', false, false, '2026-12-07', false,
  'robots.txt vieta /esop/guest/.');

INSERT INTO schema_migrations (version) VALUES ('002_seed_sources');
COMMIT;
