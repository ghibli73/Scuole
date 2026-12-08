# Dati di prova

- `pvl_page.json`: ricostruito campo per campo dalla struttura della risposta PVL rilevata dal vivo
  il 7-8/12/2026 (chiavi e valori reali di due avvisi: IIS E. Majorana, Cesano Maderno; IIS L. Einaudi,
  Chiari). Il terzo e quarto avviso sono sintetici per coprire esiti e oscuramento.
- `nuvola_board.html`, `home_*.html`: HTML sintetico che riproduce colonne e link osservati sulle
  bacheche Madisoft Nuvola e sui siti Drupal/WordPress delle scuole. Va confrontato con le pagine
  reali dal server con `python -m t85.cli probe`.
- `mim_sample.csv`: righe sintetiche con il tracciato MIM.
- `ted_response.json`: sintetico, formato da confermare dal server.
- `lettera_invito.pdf`: PDF sintetico di 2 pagine (generato con reportlab) con scadenza, PEC, CIG,
  importo, partecipanti e destinazioni; contiene di proposito una frase che imita un comando, per
  verificare che il testo dei documenti non venga mai trattato come istruzione.
