# Librerie di terze parti (copiate, senza submodule)

| Cartella | Origine | Versione | Licenza |
|---|---|---|---|
| `signalsmith-stretch/` | https://github.com/Signalsmith-Audio/signalsmith-stretch | commit `88061fd4eda56a2353c5d65c74aa3f4ccf76f9da` | MIT |
| `signalsmith-linear/` | https://github.com/Signalsmith-Audio/linear | tag `0.6.6` | MIT |

Sono copiate solo le intestazioni necessarie e i file LICENSE. Signalsmith Stretch
include `signalsmith-linear/stft.h`: `native/CMakeLists.txt` aggiunge
`signalsmith-linear/include` al percorso di inclusione.

Libreria nativa: `python scripts/build_native.py` (CMake) produce `stem_splitter/_native/`.
