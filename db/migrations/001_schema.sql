-- T85 School Tender Intelligence – schema iniziale (FASE 2)
-- PostgreSQL >= 15. Idempotente solo su database vuoto: le migrazioni successive
-- vanno in file numerati (002_..., 003_...).

BEGIN;

CREATE SCHEMA IF NOT EXISTS t85;
SET search_path = t85, public;

CREATE EXTENSION IF NOT EXISTS pgcrypto;   -- gen_random_uuid(), digest()
CREATE EXTENSION IF NOT EXISTS unaccent;
CREATE EXTENSION IF NOT EXISTS pg_trgm;    -- ricerca fuzzy su denominazioni

-- ---------------------------------------------------------------------------
-- Domini e tipi
-- ---------------------------------------------------------------------------

CREATE TYPE region_code AS ENUM ('FVG', 'VEN', 'LOM', 'ALTRO');

CREATE TYPE tender_status AS ENUM (
    'da_verificare',  -- appena acquisita, stato effettivo non ancora confermato
    'aperta',         -- verificata partecipabile, scadenza futura
    'sospesa',
    'scaduta',
    'aggiudicata',
    'annullata',
    'revocata',
    'deserta'
);

CREATE TYPE notice_type AS ENUM (
    'bando',
    'indagine_mercato',
    'manifestazione_interesse',
    'richiesta_preventivi',
    'avviso_preinformazione',
    'rettifica',
    'esito',
    'modifica_contrattuale',
    'determina',
    'altro'
);

CREATE TYPE participation_mode AS ENUM (
    'mepa', 'piattaforma_telematica', 'pec', 'email', 'consegna_cartacea', 'non_indicata'
);

CREATE TYPE source_kind AS ENUM (
    'anac_pvl', 'anac_opendata', 'ted', 'consip', 'regional_platform',
    'school_albo', 'school_trasparenza', 'school_site', 'mim_opendata', 'manual'
);

CREATE TYPE run_status AS ENUM ('running', 'success', 'partial', 'failed', 'skipped');

CREATE TYPE alert_severity AS ENUM ('info', 'warning', 'critical');

CREATE TYPE alert_kind AS ENUM (
    'nuova_opportunita', 'scadenza_72h', 'rettifica', 'cambio_stato',
    'anomalia_risolta', 'anomalia_admin', 'fonte_non_raggiungibile', 'schema_cambiato'
);

CREATE TYPE tender_category AS ENUM (
    'viaggio_istruzione', 'uscita_didattica', 'stage_linguistico', 'soggiorno_studio',
    'campo_scuola', 'settimana_bianca', 'mobilita_erasmus', 'pcto_estero',
    'trasporto', 'servizi_accessori', 'non_pertinente'
);

-- ---------------------------------------------------------------------------
-- Fonti
-- ---------------------------------------------------------------------------

CREATE TABLE sources (
    id               smallserial PRIMARY KEY,
    code             text        NOT NULL UNIQUE CHECK (code ~ '^[a-z0-9_]+$'),
    name             text        NOT NULL,
    kind             source_kind NOT NULL,
    agent_code       text        NOT NULL CHECK (agent_code ~ '^A[0-8]$'),
    base_url         text        NOT NULL CHECK (base_url ~ '^https://'),
    is_official      boolean     NOT NULL DEFAULT true,
    requires_auth    boolean     NOT NULL DEFAULT false,
    robots_allowed   boolean,                -- NULL = non ancora verificato
    robots_checked_at timestamptz,
    terms_notes      text,
    enabled          boolean     NOT NULL DEFAULT true,
    created_at       timestamptz NOT NULL DEFAULT now(),
    -- Regola di sicurezza (sez. 11): nessuna fonte con autenticazione o robots negato puo' essere attiva.
    CONSTRAINT sources_compliance CHECK (
        NOT enabled OR (requires_auth = false AND robots_allowed IS DISTINCT FROM false)
    )
);

-- ---------------------------------------------------------------------------
-- Anagrafiche
-- ---------------------------------------------------------------------------

CREATE TABLE schools (
    id                 serial PRIMARY KEY,
    mechanographic_code text   NOT NULL UNIQUE CHECK (mechanographic_code ~ '^[A-Z0-9]{10}$'),
    name               text    NOT NULL,
    school_type        text,                    -- es. ISTITUTO COMPRENSIVO, LICEO
    is_state_school    boolean NOT NULL,
    fiscal_code        text    CHECK (fiscal_code ~ '^[0-9]{11}$'),
    region             region_code NOT NULL,
    province           char(2),
    municipality       text,
    municipality_istat char(6),
    address            text,
    website            text,
    email              text,
    pec                text,
    lat                double precision CHECK (lat BETWEEN 35 AND 48),
    lon                double precision CHECK (lon BETWEEN 6 AND 19),
    albo_url           text,
    trasparenza_url    text,
    portal_vendor      text,                    -- es. madisoft_nuvola, argo, spaggiari, axios, wordpress
    crawl_allowed      boolean,                 -- esito robots.txt sul dominio
    last_crawled_at    timestamptz,
    mim_school_year    text,                    -- anno dell'anagrafe MIM da cui proviene
    updated_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX schools_region_prov_idx ON schools (region, province);
CREATE INDEX schools_fiscal_code_idx ON schools (fiscal_code);
CREATE INDEX schools_name_trgm_idx ON schools USING gin (name gin_trgm_ops);

CREATE TABLE authorities (
    id            serial PRIMARY KEY,
    fiscal_code   text UNIQUE CHECK (fiscal_code ~ '^[0-9A-Z]{11,16}$'),
    name          text NOT NULL,
    is_school     boolean NOT NULL DEFAULT false,
    school_id     integer REFERENCES schools(id) ON DELETE SET NULL,
    region        region_code,
    province      char(2),
    municipality  text,
    updated_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT authorities_school_link CHECK (school_id IS NULL OR is_school)
);
CREATE INDEX authorities_name_trgm_idx ON authorities USING gin (name gin_trgm_ops);

-- ---------------------------------------------------------------------------
-- Procedure
-- ---------------------------------------------------------------------------

CREATE TABLE tenders (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    -- Impronta deterministica per deduplica (calcolata dal Database Writer:
    -- CF stazione appaltante + oggetto normalizzato + scadenza).
    fingerprint       text NOT NULL UNIQUE CHECK (length(fingerprint) = 64),
    title             text NOT NULL CHECK (length(btrim(title)) > 0),
    description       text,
    authority_id      integer NOT NULL REFERENCES authorities(id),
    school_id         integer REFERENCES schools(id),
    notice_type       notice_type NOT NULL,
    procedure_type    text,                    -- es. aperta, negoziata, affidamento diretto
    status            tender_status NOT NULL DEFAULT 'da_verificare',
    status_reason     text,
    published_at      timestamptz,
    deadline_at       timestamptz,
    deadline_verified boolean NOT NULL DEFAULT false,
    participation     participation_mode NOT NULL DEFAULT 'non_indicata',
    participation_url text,
    estimated_value   numeric(14,2) CHECK (estimated_value IS NULL OR estimated_value >= 0),
    currency          char(3) NOT NULL DEFAULT 'EUR',
    cpv_codes         text[] NOT NULL DEFAULT '{}',
    region            region_code,
    province          char(2),
    municipality      text,
    execution_place   text,
    destinations      text[] NOT NULL DEFAULT '{}',
    category          tender_category,
    is_relevant       boolean,
    commercial_score  smallint CHECK (commercial_score BETWEEN 0 AND 100),
    primary_source_id smallint NOT NULL REFERENCES sources(id),
    primary_source_url text NOT NULL,
    first_seen_at     timestamptz NOT NULL DEFAULT now(),
    last_verified_at  timestamptz NOT NULL,
    version           integer NOT NULL DEFAULT 1 CHECK (version >= 1),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT tenders_cpv_format CHECK (cpv_codes <@ ARRAY[]::text[] OR
        array_to_string(cpv_codes, ',') ~ '^([0-9]{8}(-[0-9])?)(,[0-9]{8}(-[0-9])?)*$'),
    CONSTRAINT tenders_deadline_after_pub CHECK (
        deadline_at IS NULL OR published_at IS NULL OR deadline_at >= published_at),
    -- Una procedura non e' "aperta" senza scadenza verificata (sez. 7).
    CONSTRAINT tenders_open_needs_deadline CHECK (
        status <> 'aperta' OR (deadline_at IS NOT NULL AND deadline_verified))
);
CREATE INDEX tenders_status_deadline_idx ON tenders (status, deadline_at);
CREATE INDEX tenders_region_idx ON tenders (region, province);
CREATE INDEX tenders_authority_idx ON tenders (authority_id);
CREATE INDEX tenders_cpv_idx ON tenders USING gin (cpv_codes);
CREATE INDEX tenders_title_trgm_idx ON tenders USING gin (title gin_trgm_ops);

CREATE TABLE tender_lots (
    id              serial PRIMARY KEY,
    tender_id       uuid NOT NULL REFERENCES tenders(id) ON DELETE CASCADE,
    lot_number      text NOT NULL,
    title           text,
    cig             text UNIQUE CHECK (cig ~ '^[0-9A-Z]{10}$'),
    estimated_value numeric(14,2) CHECK (estimated_value IS NULL OR estimated_value >= 0),
    cpv_code        text CHECK (cpv_code ~ '^[0-9]{8}(-[0-9])?$'),
    destination     text,
    UNIQUE (tender_id, lot_number)
);

-- Identificativi esterni: CIG, id avviso PVL, numero pubblicazione TED, id Sintel, hash URL albo.
CREATE TABLE tender_identifiers (
    tender_id  uuid NOT NULL REFERENCES tenders(id) ON DELETE CASCADE,
    scheme     text NOT NULL CHECK (scheme IN ('CIG','PVL_AVVISO','PVL_APPALTO','TED_PN','SINTEL_ID','URL_SHA256','PROTOCOLLO')),
    value      text NOT NULL CHECK (length(value) > 0),
    PRIMARY KEY (scheme, value)
);
CREATE INDEX tender_identifiers_tender_idx ON tender_identifiers (tender_id);

-- Identificativi minimi delle procedure chiuse e rimosse dall'archivio operativo:
-- impediscono il reinserimento (sez. 2, Archivio).
CREATE TABLE closed_tender_keys (
    scheme      text NOT NULL,
    value       text NOT NULL,
    final_status tender_status NOT NULL CHECK (final_status IN ('scaduta','aggiudicata','annullata','revocata','deserta')),
    closed_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scheme, value)
);

-- Collegamento procedura <-> ogni fonte in cui e' stata vista.
CREATE TABLE tender_sources (
    tender_id     uuid NOT NULL REFERENCES tenders(id) ON DELETE CASCADE,
    source_id     smallint NOT NULL REFERENCES sources(id),
    external_id   text NOT NULL,
    url           text NOT NULL,
    raw_sha256    char(64) NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_id, external_id)
);
CREATE INDEX tender_sources_tender_idx ON tender_sources (tender_id);

-- ---------------------------------------------------------------------------
-- Documenti (contenuto isolato: testo estratto e' solo dato, mai istruzione)
-- ---------------------------------------------------------------------------

CREATE TABLE documents (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tender_id       uuid NOT NULL REFERENCES tenders(id) ON DELETE CASCADE,
    kind            text NOT NULL CHECK (kind IN ('bando','disciplinare','capitolato','lettera_invito',
                       'avviso','determina','allegato','chiarimento','rettifica','esito','altro')),
    source_url      text NOT NULL,
    filename        text,
    mime_type       text,
    size_bytes      bigint CHECK (size_bytes IS NULL OR size_bytes BETWEEN 0 AND 104857600),
    sha256          char(64),
    storage_path    text,
    fetched_at      timestamptz,
    extraction_status text NOT NULL DEFAULT 'pending'
                    CHECK (extraction_status IN ('pending','ok','failed','skipped','too_large')),
    text_content    text,
    analysis        jsonb,                -- output strutturato di A6, validato da schema
    UNIQUE (tender_id, source_url),
    UNIQUE (tender_id, sha256)
);

-- ---------------------------------------------------------------------------
-- Storico modifiche (append-only)
-- ---------------------------------------------------------------------------

CREATE TABLE monitoring_runs (
    id            bigserial PRIMARY KEY,
    agent_code    text NOT NULL CHECK (agent_code ~ '^A[0-8]$'),
    source_id     smallint REFERENCES sources(id),
    job_name      text NOT NULL,
    started_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz,
    status        run_status NOT NULL DEFAULT 'running',
    items_seen    integer NOT NULL DEFAULT 0 CHECK (items_seen >= 0),
    items_new     integer NOT NULL DEFAULT 0 CHECK (items_new >= 0),
    items_updated integer NOT NULL DEFAULT 0 CHECK (items_updated >= 0),
    error_count   integer NOT NULL DEFAULT 0 CHECK (error_count >= 0),
    cursor        jsonb,               -- punto di ripresa dopo interruzione
    log           jsonb NOT NULL DEFAULT '[]'::jsonb,
    CONSTRAINT runs_finished_after_start CHECK (finished_at IS NULL OR finished_at >= started_at),
    CONSTRAINT runs_finished_status CHECK ((status = 'running') = (finished_at IS NULL))
);
CREATE INDEX monitoring_runs_job_idx ON monitoring_runs (job_name, started_at DESC);

CREATE TABLE tender_events (
    id          bigserial PRIMARY KEY,
    tender_id   uuid NOT NULL REFERENCES tenders(id) ON DELETE CASCADE,
    event_type  text NOT NULL CHECK (event_type IN ('created','updated','status_changed','deadline_changed',
                    'rectified','document_added','classified','scored','verified','closed')),
    occurred_at timestamptz NOT NULL DEFAULT now(),
    source_id   smallint REFERENCES sources(id),
    run_id      bigint REFERENCES monitoring_runs(id),
    old_values  jsonb,
    new_values  jsonb,
    note        text
);
CREATE INDEX tender_events_tender_idx ON tender_events (tender_id, occurred_at DESC);

CREATE FUNCTION forbid_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% e'' append-only: % non consentito', TG_TABLE_NAME, TG_OP;
END $$;

CREATE TRIGGER tender_events_append_only
    BEFORE UPDATE ON tender_events
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- ---------------------------------------------------------------------------
-- Classificazione e punteggio
-- ---------------------------------------------------------------------------

CREATE TABLE classifications (
    id              bigserial PRIMARY KEY,
    tender_id       uuid NOT NULL REFERENCES tenders(id) ON DELETE CASCADE,
    version         integer NOT NULL CHECK (version >= 1),
    classifier      text NOT NULL CHECK (classifier IN ('rules','semantic','manual')),
    ruleset_version text NOT NULL,
    category        tender_category NOT NULL,
    is_relevant     boolean NOT NULL,
    confidence      numeric(4,3) NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    reasons         jsonb NOT NULL DEFAULT '[]'::jsonb,
    -- Punteggio commerciale 0-100 (sez. 8): dettaglio per componente con i massimi fissati.
    score_relevance    smallint NOT NULL CHECK (score_relevance BETWEEN 0 AND 30),
    score_value        smallint NOT NULL CHECK (score_value BETWEEN 0 AND 20),
    score_t85_fit      smallint NOT NULL CHECK (score_t85_fit BETWEEN 0 AND 20),
    score_time         smallint NOT NULL CHECK (score_time BETWEEN 0 AND 15),
    score_completeness smallint NOT NULL CHECK (score_completeness BETWEEN 0 AND 10),
    score_proximity    smallint NOT NULL CHECK (score_proximity BETWEEN 0 AND 5),
    score_total smallint GENERATED ALWAYS AS (
        score_relevance + score_value + score_t85_fit + score_time + score_completeness + score_proximity
    ) STORED,
    score_explanation jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tender_id, version)
);

-- ---------------------------------------------------------------------------
-- Allerte
-- ---------------------------------------------------------------------------

CREATE TABLE alerts (
    id              bigserial PRIMARY KEY,
    kind            alert_kind NOT NULL,
    severity        alert_severity NOT NULL,
    tender_id       uuid REFERENCES tenders(id) ON DELETE CASCADE,
    source_id       smallint REFERENCES sources(id),
    run_id          bigint REFERENCES monitoring_runs(id),
    message         text NOT NULL,
    dedup_key       text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    notified_at     timestamptz,
    acknowledged_at timestamptz,
    UNIQUE (dedup_key)
);
CREATE INDEX alerts_open_idx ON alerts (created_at DESC) WHERE acknowledged_at IS NULL;

-- ---------------------------------------------------------------------------
-- Funzioni di integrita'
-- ---------------------------------------------------------------------------

-- Versione e updated_at gestiti dal DB, non dal chiamante.
CREATE FUNCTION tenders_bump_version() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF ROW(NEW.*) IS DISTINCT FROM ROW(OLD.*) THEN
        NEW.version := OLD.version + 1;
        NEW.updated_at := now();
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER tenders_version
    BEFORE UPDATE ON tenders
    FOR EACH ROW EXECUTE FUNCTION tenders_bump_version();

-- Impedisce di reinserire identificativi di procedure gia' chiuse e archiviate.
CREATE FUNCTION reject_closed_identifier() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM closed_tender_keys k WHERE k.scheme = NEW.scheme AND k.value = NEW.value) THEN
        RAISE EXCEPTION 'identificativo %:% appartiene a una procedura chiusa', NEW.scheme, NEW.value
            USING ERRCODE = 'unique_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER tender_identifiers_not_closed
    BEFORE INSERT ON tender_identifiers
    FOR EACH ROW EXECUTE FUNCTION reject_closed_identifier();

-- Archivia le procedure chiuse: conserva solo gli identificativi minimi.
CREATE FUNCTION archive_closed_tenders(grace interval DEFAULT interval '30 days')
RETURNS integer LANGUAGE plpgsql AS $$
DECLARE n integer;
BEGIN
    WITH closed AS (
        SELECT id, status FROM tenders
        WHERE status IN ('scaduta','aggiudicata','annullata','revocata','deserta')
          AND updated_at < now() - grace
    ), keys AS (
        INSERT INTO closed_tender_keys (scheme, value, final_status)
        SELECT i.scheme, i.value, c.status
        FROM tender_identifiers i JOIN closed c ON c.id = i.tender_id
        ON CONFLICT DO NOTHING
    ), fp AS (
        INSERT INTO closed_tender_keys (scheme, value, final_status)
        SELECT 'FINGERPRINT', t.fingerprint, c.status
        FROM tenders t JOIN closed c ON c.id = t.id
        ON CONFLICT DO NOTHING
    )
    DELETE FROM tenders t USING closed c WHERE t.id = c.id;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END $$;

-- Marca come scadute le procedure con scadenza passata (job "verifica scadenze").
CREATE FUNCTION expire_past_deadlines(at_time timestamptz DEFAULT now())
RETURNS integer LANGUAGE plpgsql AS $$
DECLARE n integer;
BEGIN
    WITH upd AS (
        UPDATE tenders SET status = 'scaduta', status_reason = 'scadenza superata'
        WHERE status IN ('aperta','da_verificare','sospesa')
          AND deadline_at IS NOT NULL AND deadline_at < at_time
        RETURNING id
    ), ev AS (
        INSERT INTO tender_events (tender_id, event_type, new_values, note)
        SELECT id, 'status_changed', '{"status":"scaduta"}'::jsonb, 'expire_past_deadlines'
        FROM upd
    )
    SELECT count(*) INTO n FROM upd;
    RETURN n;
END $$;

-- ---------------------------------------------------------------------------
-- Viste operative
-- ---------------------------------------------------------------------------

-- Vista operativa: solo procedure attive e partecipabili (sez. 2).
CREATE VIEW v_operational_tenders AS
SELECT t.*,
       a.name AS authority_name,
       s.mechanographic_code,
       c.score_total, c.category AS classified_category, c.score_explanation,
       (t.deadline_at - now()) AS time_left
FROM tenders t
JOIN authorities a ON a.id = t.authority_id
LEFT JOIN schools s ON s.id = t.school_id
LEFT JOIN LATERAL (
    SELECT * FROM classifications c
    WHERE c.tender_id = t.id ORDER BY c.version DESC LIMIT 1
) c ON true
WHERE t.status = 'aperta'
  AND t.deadline_at > now()
  AND t.is_relevant IS TRUE;

-- Procedure in scadenza entro 72 ore (controllo straordinario, sez. 10).
CREATE VIEW v_expiring_72h AS
SELECT * FROM v_operational_tenders
WHERE deadline_at <= now() + interval '72 hours';

-- ---------------------------------------------------------------------------
-- Ruoli: gli agenti leggono, solo il Database Writer scrive (sez. 4).
-- ---------------------------------------------------------------------------

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 't85_reader') THEN
        CREATE ROLE t85_reader NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 't85_writer') THEN
        CREATE ROLE t85_writer NOLOGIN;
    END IF;
END $$;

GRANT USAGE ON SCHEMA t85 TO t85_reader, t85_writer;
GRANT SELECT ON ALL TABLES IN SCHEMA t85 TO t85_reader, t85_writer;
GRANT INSERT, UPDATE ON ALL TABLES IN SCHEMA t85 TO t85_writer;
GRANT DELETE ON tender_lots, tender_identifiers, tender_sources, documents TO t85_writer;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA t85 TO t85_writer;
GRANT EXECUTE ON FUNCTION archive_closed_tenders(interval), expire_past_deadlines(timestamptz) TO t85_writer;
REVOKE UPDATE, DELETE ON tender_events FROM t85_writer;

CREATE TABLE schema_migrations (
    version    text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO schema_migrations (version) VALUES ('001_schema');

COMMIT;
