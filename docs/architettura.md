# T85 School Tender Intelligence – Architettura (FASE 2)

Versione 0.2 · 8 dicembre 2026

## 1. Principi

- **Fonti senza autorizzazioni.** Si usano solo fonti pubbliche che non richiedono login e il cui `robots.txt` consente la lettura. La regola è imposta anche dal database (vincolo `sources_compliance`): una fonte con autenticazione o robots negato non può essere attiva.
- **Priorità ai portali delle scuole.** Le scuole non aderenti all'accordo quadro Consip comprano i viaggi sotto 140.000 euro con affidamento diretto, spesso preceduto da indagine di mercato o richiesta di preventivi pubblicata su albo online o Amministrazione trasparente. È il mercato accessibile a Turismo 85 (vedi `docs/fonti.md`).
- **Agenti che leggono, un solo servizio che scrive.** Gli agenti producono candidati in JSON validati da schema. Solo il Database Writer, codice deterministico senza LLM, scrive nel database con il ruolo `t85_writer`.
- **Documenti isolati.** Il testo di bandi e allegati è un dato, mai un'istruzione. A6 estrae solo campi con citazione testuale; i campi senza citazione vengono scartati.
- **Nessuna azione verso l'esterno.** Il sistema non partecipa a gare, non invia candidature né comunicazioni a nome di Turismo 85.

## 2. Componenti

```mermaid
flowchart LR
    subgraph Fonti pubbliche
        PVL[ANAC PVL]
        TED[TED Search API]
        SCH[Albi e trasparenza scuole]
        MIM[Anagrafe scuole MIM]
        SIN[Sintel Lombardia]
        CON[Pagina AQ Consip 2919]
    end
    subgraph Worker
        A0[A0 Orchestrator + scheduler]
        A1[A1 ANAC]
        A2[A2 TED]
        A3[A3 Consip]
        A4[A4 School crawler]
        A5[A5 Regional scout]
        A6[A6 Document analyst]
        A7[A7 Classifier]
        A8[A8 Quality monitor]
        W[Database Writer deterministico]
    end
    DB[(PostgreSQL)]
    WEB[Dashboard web + notifiche]
    PVL --> A1
    TED --> A2
    CON --> A3
    SCH --> A4
    MIM --> A4
    SIN --> A5
    A0 --> A1 & A2 & A3 & A4 & A5 & A8
    A1 & A2 & A4 & A5 --> W
    W --> A6 --> W
    W --> A7 --> W
    A8 --> W
    W --> DB
    DB --> WEB
    DB --> A0
```

| Componente | Tecnologia proposta | Note |
|---|---|---|
| Database | PostgreSQL 16 | Schema `t85`, migrazioni numerate in `db/migrations` |
| Worker e scheduler | Python 3.12 + coda di job su PostgreSQL (Procrastinate o APScheduler con job store SQL) | Lo stato dei job vive nel database: un riavvio riprende dal `cursor` dell'ultimo run |
| Database Writer | Modulo Python deterministico | Unico con permessi di scrittura |
| Classificazione | Regole deterministiche (`config/search`), LLM solo per casi ambigui | Output validato da `config/schemas/classification.json` |
| Dashboard | FastAPI + frontend responsive | FASE 6 |
| Esecuzione | Docker Compose sul server privato del committente | `docker-compose.yml` contiene per ora solo il database |
| Backup | `pg_dump` notturno (job `db_backup`) con rotazione 14 giorni | Ripristino documentato in FASE 8 |

## 3. Flusso di una procedura

1. L'agente di fonte (A1, A2, A4, A5) produce un candidato conforme a `config/schemas/tender_candidate.json`.
2. Il Writer cerca la procedura per identificativi (`CIG`, id avviso PVL, numero TED, id Sintel, hash URL) e poi per impronta (codice fiscale della stazione appaltante + oggetto normalizzato + scadenza).
3. Se l'identificativo è in `closed_tender_keys`, il candidato viene scartato (procedura già chiusa e archiviata).
4. Nuova procedura: inserita con stato `da_verificare`, evento `created`. Procedura nota: aggiornata, evento con valori vecchi e nuovi.
5. A6 analizza i documenti, A7 classifica e calcola il punteggio, entrambi passando dal Writer.
6. A8 promuove a `aperta` solo con scadenza futura verificata (vincolo `tenders_open_needs_deadline`), poi la procedura compare in `v_operational_tenders`.
7. Alla scadenza `expire_past_deadlines()` la marca `scaduta`; dopo 30 giorni `archive_closed_tenders()` la cancella conservando solo gli identificativi.

## 4. Modello dati

Tabelle principali (dettaglio in `db/migrations/001_schema.sql`):

| Tabella | Contenuto | Vincoli chiave |
|---|---|---|
| `sources` | Fonti con esito verifica robots e termini | Fonte attiva solo se conforme |
| `schools` | Anagrafe MIM: codice meccanografico, sito, albo, piattaforma, esito robots | Codice meccanografico univoco |
| `authorities` | Stazioni appaltanti, collegate alla scuola se è un istituto | CF univoco |
| `tenders` | Procedura con fonte primaria e `last_verified_at` obbligatori | Impronta univoca, `aperta` solo con scadenza verificata, versione automatica |
| `tender_lots` | Lotti con CIG | CIG univoco e formato valido |
| `tender_identifiers` | Identificativi esterni | Rifiuta identificativi di procedure chiuse |
| `closed_tender_keys` | Identificativi minimi delle procedure archiviate | Anti-reinserimento |
| `tender_sources` | In quali fonti è stata vista la procedura | Una riga per fonte e id esterno |
| `documents` | Documenti scaricati, hash, testo estratto, analisi | Max 100 MB, deduplica per hash |
| `tender_events` | Storico modifiche | Append-only (trigger e permessi) |
| `classifications` | Categoria, pertinenza, punteggio per componente | Massimi 30/20/20/15/10/5, totale calcolato dal DB |
| `monitoring_runs` | Esecuzioni dei job con cursore di ripresa | Stato coerente con la fine del run |
| `alerts` | Notifiche e anomalie | Deduplica per chiave |

Viste: `v_operational_tenders` (solo aperte, pertinenti, non scadute) e `v_expiring_72h`.

## 5. Agenti

Ogni agente ha un file in `config/agents/` con istruzioni, fonti e strumenti autorizzati, schema di output, gestione errori, log e limiti di ritmo. Il formato è validato da `config/agent.schema.json`. Per tutti: autenticazione richiesta, robots negato o CAPTCHA fermano l'agente e generano un alert per l'amministratore.

| Agente | Fonti | Frequenza |
|---|---|---|
| A0 Master Orchestrator | – | Continuo |
| A1 ANAC Intelligence | PVL (open data BDNCP disattivato) | Ogni 4 ore |
| A2 TED Intelligence | TED Search API | Ogni 4 ore |
| A3 Consip MEPA Intelligence | Pagina pubblica AQ ID 2919 | Ogni 8 ore |
| A4 School Web Crawler | Anagrafe MIM, siti e albi delle scuole | Giornaliero (notte) |
| A5 Regional Scout | Sintel; APPTEL e eAppaltiFVG solo ricontrollo robots mensile | Giornaliero |
| A6 Document Analyst | Documenti collegati alle procedure attive (PDF, HTML) | Ogni 4 ore, dopo le scansioni |
| A7 Classifier Matcher | Database | Ogni 4 ore, poi promozione e nuove opportunità |
| A8 Quality Monitor | Fonti primarie delle procedure attive | Ogni 4 ore, ogni ora per le 72 ore |

### Classificazione e punteggio (FASE 5)

- **A7** (`t85/classify.py`) usa solo regole: parole chiave e sinonimi, CPV, esclusioni forti (mensa, pulizie, concorsi) ed esclusioni deboli (trasporto scolastico quotidiano, scuolabus, soggiorni climatici) che valgono solo se il testo non parla di viaggi. Serve anche un destinatario scolastico: stazione appaltante scolastica oppure parole come alunni, classi, anno scolastico. Se c'è solo il CPV la confidenza è 0,6 e il motivo dice "da verificare".
- **Punteggio** (`t85/scoring.py`): componenti di `config/scoring.yaml` con giorni lavorativi (festivi nazionali esclusi). Una procedura non pertinente vale 0. Un ordinativo su AQ Consip ha adeguatezza T85 pari a 0. Ogni versione è salvata in `classifications` con il dettaglio dei punti; si crea una nuova versione solo se cambia qualcosa.
- **A6** (`t85/documents.py`) scarica i documenti con le stesse regole di cortesia (robots, ritmo, HTTPS, niente login o CAPTCHA) ed estrae con espressioni regolari: scadenza con ora, modalità e indirizzo di partecipazione, CIG, importo, partecipanti, date e destinazioni. Ogni valore porta citazione e pagina. Il testo è trattato solo come dato. I campi mancanti della procedura vengono completati; una scadenza già verificata dalla fonte non viene mai sovrascritta: la differenza genera un'allerta.
- Dopo la classificazione le procedure complete passano ad "aperta" e generano l'allerta "nuova opportunità" una sola volta.

## 6. Strategia per i portali delle scuole (A4)

1. Elenco istituti dall'anagrafe MIM 2026/27 (statali e paritarie), filtrato su FVG, Veneto e Lombardia.
2. Per ogni dominio: lettura di `robots.txt`, esito salvato in `schools.crawl_allowed`. Dominio negato: nessuna lettura.
3. Riconoscimento della piattaforma dell'albo e adattatore dedicato. Madisoft Nuvola (`nuvola.madisoft.it`) consente la lettura con `Crawl-delay: 4`, che il crawler rispetta. Argo, Spaggiari e Axios vanno verificati in FASE 3 perché le loro pagine `robots.txt` non sono state leggibili da questo ambiente.
4. Siti WordPress (tema Design Scuole Italia): lettura dei feed RSS pubblici dove esistono, più leggeri dello scraping.
5. Solo titoli ed elenchi a ogni passaggio; download del documento solo se il titolo corrisponde alle parole chiave.
6. Una richiesta per dominio alla volta, almeno 4 secondi tra richieste.

## 7. Sicurezza

- Credenziali solo in `.env` (escluso da git) o nel gestore segreti del server; `.env.example` documenta le variabili.
- Database esposto solo su `127.0.0.1`.
- Ruoli PostgreSQL: `t85_reader` (dashboard, agenti), `t85_writer` (Database Writer). Nessuno può modificare `tender_events`.
- Documenti scaricati: limite 25 MB per agente, 100 MB nel DB, nessuna esecuzione di macro o script.

## 8. Decisioni aperte

- Sistema operativo e risorse del server privato (serve Docker e accesso libero a internet in uscita).
- Destinazioni e tipologie di viaggio in cui Turismo 85 è più forte (`t85_destinations` in `config/scoring.yaml`).
- Provincia della sede di Turismo 85 per il punteggio di prossimità.
- Se Turismo 85 è abilitata a MePA o fa parte di un raggruppamento aggiudicatario dell'AQ Consip ID 2919.
- Canale delle notifiche (email, Telegram o altro).
