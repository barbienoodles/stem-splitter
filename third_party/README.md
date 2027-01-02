# Librerie di terze parti (copiate, senza submodule)

| Cartella | Origine | Versione | Licenza |
|---|---|---|---|
| `signalsmith-stretch/` | https://github.com/Signalsmith-Audio/signalsmith-stretch | commit `88061fd4eda56a2353c5d65c74aa3f4ccf76f9da` | MIT |
| `signalsmith-linear/` | https://github.com/Signalsmith-Audio/linear | tag `0.6.6` | MIT |

Sono copiate solo le intestazioni necessarie e i file LICENSE. Signalsmith Stretch
include `signalsmith-linear/stft.h`: `native/CMakeLists.txt` aggiunge
`signalsmith-linear/include` al percorso di inclusione.

Libreria nativa: `python scripts/build_native.py` (CMake) produce `stem_splitter/_native/`.

## Modifiche di Banana Split a Signalsmith Stretch

`signalsmith-stretch.h` è la nostra copia migliorata: ogni modifica è marcata `Banana Split:` nel codice.

1. **Formanti con "true envelope"** (`setFormantTrueEnvelope`, `bsComputeTrueEnvelope`).
   L'inviluppo originale (peak-hold con decadimento legato a una stima di f0 molto grezza) su voci
   separate sbaglia spesso f0 e lascia i formanti seguire la tonalità (voce da "chipmunk" a +5,
   "inscatolata" a −3). Al suo posto: f0 per autocorrelazione (corretta per la finestra),
   true envelope cepstrale (Röbel & Rodet 2005) di ordine pari a metà periodo, partendo
   dall'interpolazione tra le armoniche; inviluppo piatto sotto la fondamentale.
   Si escludono DC e rombo sotto 0,75·f0Min. Attivo solo se chiamato esplicitamente (profilo voce):
   il resto del motore è invariato. Punti di aggancio in `updateFormants()`: al passo 0, dopo la
   somma delle energie dei canali, `bsComputeTrueEnvelope()` sostituisce `estimateFrequency()`;
   al passo 1 si salta il peak-hold originale. Il passo 2 (applicazione del rapporto) è quello originale.

Fuori dalla libreria (codice nostro, `native/`): `bs_preecho.h` limita il pre-eco dopo i cambi di
velocità (senza cambiare il livello dei suoni stabili, anche con trasposizione); `bs_stretch.cpp` sceglie la finestra per profilo (batteria 40 ms, voce 70–120 ms secondo
la tessitura, resto 120 ms).
