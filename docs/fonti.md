# Fonti dati – esito FASE 1 e verifiche FASE 2

Aggiornato all'8 dicembre 2026. Report completo della FASE 1: documento "T85 School Tender Intelligence – FASE 1: Analisi tecnica delle fonti".

## Contesto di mercato: AQ Consip Viaggi di istruzione (ID 2919)

- Consip ha aggiudicato un accordo quadro nazionale per viaggi di istruzione e stage linguistici, 10 lotti, aggiudicazione efficace dal 23/12/2025 ([Consip](https://www.consip.it/bandi/aq-viaggi-di-istruzione-id-2919)). Il MIM lo ha comunicato con nota prot. 2870 del 23/03/2026 ([Dirigentiscuola](https://www.dirigentiscuola.org/viaggi-distruzione-come-procedere-dopo-laccordo-quadro-consip-per-gli-affidamenti-sotto-e-sopra-soglia/)).
- Lombardia è nel sub-lotto 1.1, Veneto e Friuli Venezia Giulia nel sub-lotto 1.5 (Nord-Est), stage linguistici del Nord nel sub-lotto 2.1 ([guida AQ](https://www.dsga-aida.it/wp-content/uploads/2026/03/ID-2919-Guida-AQ-v3.pdf)). Durata 18 mesi dall'attivazione, prorogabile di 6.
- Aggiudicatari dei lotti viaggi: RTI Avion Travel – Mondo Scuola Viaggi – Svetatour – Hinterland Turismo; Giocamondo Study; Mondilla Italia; RTI Zainetto Verde – Wep.
- L'AQ si usa per fabbisogni complessivi sopra 140.000 euro. Sotto 140.000 euro le scuole possono ancora procedere con affidamento diretto; tra 140.000 e 216.000 euro con procedura negoziata ([Assoturismo](https://assoturismo.confesercenti.it/appalti-scolastici-per-viaggi-stage-linguistici-e-scambi-culturali-2026-27/)).
- Conseguenza per T85: il mercato accessibile sono gli affidamenti sotto soglia e le procedure negoziate, pubblicati soprattutto su albi e Amministrazione trasparente delle scuole e, in parte, su ANAC PVL come indagini di mercato.

## Stato delle fonti

| Fonte | Stato | Motivo |
|---|---|---|
| ANAC PVL | Attiva | GET JSON pubblico, robots consente; endpoint non documentato |
| TED Search API | Attiva | API pubblica senza autenticazione |
| Pagina AQ Consip 2919 | Attiva | Solo monitoraggio informativo |
| Anagrafe scuole MIM | Attiva | IODL 2.0 |
| Albi e trasparenza scuole | Attiva, per dominio | Robots verificato dominio per dominio; Nuvola consente con Crawl-delay 4 |
| Sintel Lombardia | Attiva | Ricerca pubblica senza login |
| Open data ANAC | Disattivata | WAF ha respinto le letture; da riverificare dal server |
| MePA / acquistinretepa | Disattivata | robots.txt vieta |
| APPTEL Veneto | Disattivata | robots.txt vieta |
| eAppaltiFVG | Disattivata | robots.txt vieta `/esop/guest/` |

## Piattaforme degli albi scolastici

| Piattaforma | Esito verifica | Note |
|---|---|---|
| Madisoft Nuvola | robots.txt consente, `Crawl-delay: 4` | Molto diffusa nelle tre regioni (documenti pubblici indicizzati di istituti UD, GO, VE, TV, VI, MI, BG). I file sono in `/file/api/public-file-preview/<codice meccanografico>/<uuid>` |
| Argo | Da verificare in FASE 3 | robots.txt non leggibile da questo ambiente |
| Spaggiari | Da verificare in FASE 3 | robots.txt non leggibile da questo ambiente |
| Axios | Da verificare in FASE 3 | – |
| Siti WordPress delle scuole | Da verificare per dominio | Feed RSS dove disponibili |
