# Installazione e verifica sul server

Il sistema gira in Docker, così funziona allo stesso modo su Linux, Windows e macOS.

## 1. Requisiti del server

- Docker con Docker Compose. Per controllare, aprire un terminale e lanciare:
  ```bash
  docker --version
  docker compose version
  ```
  Se i comandi non esistono: su Linux installare Docker Engine (https://docs.docker.com/engine/install/),
  su Windows o macOS installare Docker Desktop (https://docs.docker.com/desktop/).
- Accesso a internet in uscita verso i siti PA (ANAC, TED, siti delle scuole, Madisoft Nuvola).
- Almeno 2 GB di RAM e 10 GB di disco liberi.
- Il server deve restare acceso: i job pianificati gireranno lì.

## 2. Primo avvio

```bash
git clone https://github.com/ghibli73/Scuole.git
cd Scuole
cp .env.example .env          # poi aprire .env e scegliere una password
docker compose up -d db
docker compose run --rm app migrate
```

## 3. Verifica delle fonti dal vivo (accettazione FASE 3)

```bash
docker compose run --rm app probe
```

Risultato atteso: una riga `OK` per `anac_pvl`, `ted` e `school_portals (Nuvola)`.
`SourceUnreachable` indica un problema di rete del server; `RobotsDenied` indica che la fonte vieta
l'accesso automatico e va segnalato.

## 4. Caricamento delle scuole e prima acquisizione

```bash
docker compose run --rm app load-mim                    # anagrafe MIM 2026/27 (circa 160 MB)
docker compose run --rm app discover-schools --province UD --limit 20
docker compose run --rm app run pvl --dry-run           # mostra senza salvare
docker compose run --rm app run pvl                     # salva nel database
docker compose run --rm app run schools --limit 20
docker compose run --rm app run ted
```

Ogni esecuzione stampa visti, nuovi, aggiornati ed errori, e resta registrata in `t85.monitoring_runs`.

## 5. Automazioni permanenti (FASE 4)

```bash
docker compose up -d worker            # avvia lo scheduler; riparte da solo dopo un riavvio
docker compose logs -f worker          # segue l'attivita (Ctrl+C per uscire)
docker compose run --rm app jobs list  # lavori, prossime esecuzioni, errori, sospensioni
docker compose run --rm app alerts     # allerte aperte (scadenze 72 ore, anomalie)
docker compose run --rm app jobs run anac_pvl_scan    # esecuzione manuale di un lavoro
docker compose run --rm app jobs resume schools_crawl # riattiva un lavoro sospeso
docker compose run --rm app tenders --why           # gare pertinenti per punteggio, con il motivo
docker compose run --rm app tenders --all --why     # anche quelle scartate
```

Su Windows le automazioni girano finche Docker Desktop e acceso. In Docker Desktop, Settings > General,
lasciare attivo "Start Docker Desktop when you sign in to your computer". Il PC deve restare acceso e con
l'utente connesso; se si spegne, alla riaccensione ogni lavoro mancato viene recuperato una volta.

## 6. Backup

Il lavoro `db_backup` salva ogni notte alle 01:00 una copia in `./backups` e conserva le ultime 14.
Backup manuale:

```bash
docker compose run --rm app backup /backups
```

Ripristino (sovrascrive il database):

```bash
docker compose stop worker
docker compose exec -T db pg_restore -U t85_app -d t85 --clean --if-exists < backups/NOMEFILE.dump
docker compose start worker
```

## 7. Aggiornamento

```bash
git pull
docker compose build app worker
docker compose up -d worker      # applica le migrazioni all'avvio
```
