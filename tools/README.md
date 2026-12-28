# Strumenti di sviluppo

## Test cieco A/B contro Rubber Band (`ab_test.py`)

Confronta il nostro motore (Signalsmith Stretch) con Rubber Band R3 sullo stesso materiale
(stem voce e mix ricomposto dalle sorgenti non elaborate), su 5 casi
(+2, −3, +5 semitoni; velocità 80% e 120%) per voce e mix: 10 coppie A/B.

```bash
.venv/bin/python tools/ab_test.py "brano.mp3" cartella_uscita [--inizio 45] [--durata 20] [--seme N]
```

- Separa una sola volta con Demucs (`htdemucs`) e salva le sorgenti in `cartella_uscita/_cache`;
  le esecuzioni successive (anche dopo aver cambiato i parametri del motore) saltano la separazione.
  Per rifarla, cancella `_cache`.
- Produce `coppia-NN-A.wav` / `coppia-NN-B.wav` (estratto di 20 s, 16 bit, 44,1 kHz, volume allineato),
  `ISTRUZIONI.txt`, `scheda.txt`, `coppie.zip` (solo da ascoltare) e `CHIAVE.txt`
  (quale file è il nostro: non aprirla prima di aver compilato la scheda).

### Installare Rubber Band

```bash
sudo apt install rubberband-cli     # Debian / Ubuntu
brew install rubberband             # macOS
```

Senza Rubber Band lo script si ferma con questo promemoria.

### Licenza

Rubber Band è GPL: viene usato **solo** come programma esterno in questo strumento di test.
Non è una dipendenza dell'app, non viene incluso né collegato negli installer.
