# T85 School Tender Intelligence

Piattaforma per Turismo 85 che intercetta gare e opportunità pubbliche per viaggi di istruzione, stage linguistici e mobilità scolastica nelle regioni pilota Friuli Venezia Giulia, Veneto e Lombardia.

## Stato

| Fase | Stato |
|---|---|
| 1. Analisi tecnica delle fonti | Completata, vedi `docs/fonti.md` |
| 2. Progettazione database e architettura | Completata e approvata |
| 3. Connettori di acquisizione | Completata e verificata dal vivo |
| 4. Agenti e automazioni | Completata, attiva sul PC |
| 5. Classificazione, punteggio, analisi documenti | Completata, attiva sul PC |
| 6. Dashboard ed email giornaliera | In revisione |
| 7–8 | Da fare |

## Contenuto

- `docs/architettura.md` – architettura, agenti, flusso dati, sicurezza, decisioni aperte
- `docs/fonti.md` – fonti verificate e contesto di mercato (AQ Consip ID 2919)
- `docs/installazione.md` – installazione con Docker e verifica dal vivo
- `t85/` – client HTTP conforme, Database Writer, connettori PVL, TED, anagrafe MIM, albi scolastici, riga di comando
- `t85/scheduler.py`, `t85/jobs.py`, `t85/cron.py` – scheduler persistente (A0) e lavori degli agenti
- `db/migrations/` – schema PostgreSQL e fonti iniziali
- `config/agents/` – configurazione degli agenti A0–A8
- `config/schemas/` – schemi JSON degli output degli agenti
- `config/search/` – codici CPV, parole chiave e sinonimi
- `config/scoring.yaml` – punteggio commerciale 0–100
- `config/schedule.yaml` – pianificazione dei job
- `tests/` – test di schema e configurazioni

## Installazione (sviluppo)

Requisiti: Python 3.11+, PostgreSQL 15+ (oppure Docker).

```bash
cp .env.example .env            # impostare la password
docker compose up -d db         # oppure un PostgreSQL esistente
pip install -e ".[dev]"
export T85_DATABASE_URL=postgresql://t85_app:<password>@localhost:5432/t85
python -m t85.migrate           # applica le migrazioni
```

## Test

```bash
export T85_TEST_ADMIN_DSN=postgresql://postgres:<password>@localhost:5432/postgres
pytest -q
```

I test creano un database temporaneo, applicano le migrazioni e lo eliminano. Girano anche su GitHub Actions a ogni push.
