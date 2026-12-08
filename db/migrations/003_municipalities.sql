-- Comuni delle regioni pilota ricavati dall'anagrafe scuole MIM (tutte le sedi),
-- usati per attribuire provincia e regione a un luogo indicato solo per nome.
BEGIN;
SET search_path = t85, public;

CREATE TABLE municipalities (
    name_norm  text PRIMARY KEY,
    name       text NOT NULL,
    province   char(2) NOT NULL,
    region     region_code NOT NULL,
    istat_code char(4)
);

GRANT SELECT ON municipalities TO t85_reader, t85_writer;
GRANT INSERT, UPDATE ON municipalities TO t85_writer;

INSERT INTO schema_migrations (version) VALUES ('003_municipalities');
COMMIT;
