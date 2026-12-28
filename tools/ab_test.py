#!/usr/bin/env python
"""Test cieco A/B: il nostro motore (Signalsmith Stretch) contro Rubber Band R3.

Uso:  python tools/ab_test.py <brano> <cartella_uscita> [--inizio 45] [--durata 20] [--seme N] [--riusa]

Rubber Band è un programma esterno usato SOLO qui (licenza GPL): non è una dipendenza dell'app.
Le sorgenti non elaborate (Demucs htdemucs) si separano una volta e si salvano in cache
nella cartella di uscita; con --riusa (o se la cache esiste) la separazione si salta.
"""

from __future__ import annotations

import argparse
import random
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SR = 44100
FADE_S = 0.010
HEADROOM = 0.89  # picco massimo dopo l'allineamento di volume (~ -1 dBFS)
MARGINE_S = 6.0  # contesto sorgente prima/dopo l'estratto, per evitare i bordi del motore

# (descrizione, semitoni, velocità)
CASI = [(f"{s:+d} semitoni", s, 1.0) for s in (2, -3, 5)] + [
    ("0 semitoni, velocità 80%", 0, 0.8), ("0 semitoni, velocità 120%", 0, 1.2)]
MATERIALI = ("voce", "mix")


# ---------------------------------------------------------------- funzioni pure (testate)

def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64)))) if x.size else 0.0


def fade(x: np.ndarray, sr: int = SR, secondi: float = FADE_S) -> np.ndarray:
    """Dissolvenza lineare in ingresso e in uscita (copia)."""
    n = min(int(sr * secondi), x.shape[-1] // 2)
    out = x.astype(np.float32).copy()
    if n > 0:
        ramp = np.linspace(0.0, 1.0, n, dtype=np.float32)
        out[..., :n] *= ramp
        out[..., -n:] *= ramp[::-1]
    return out


def match_pair(a: np.ndarray, b: np.ndarray, headroom: float = HEADROOM):
    """Porta A e B allo stesso RMS, con lo stesso margine: nessuno dei due supera `headroom`."""
    ra, rb = rms(a), rms(b)
    if ra <= 0 or rb <= 0:
        raise ValueError("Una delle due tracce è silenziosa.")
    pa, pb = float(np.abs(a).max()), float(np.abs(b).max())
    target = min(ra, rb, headroom * ra / pa, headroom * rb / pb)
    return (a * np.float32(target / ra)).astype(np.float32), (b * np.float32(target / rb)).astype(np.float32)


def fit_length(x: np.ndarray, n: int) -> np.ndarray:
    """Taglia o riempie di zeri (in coda) per avere esattamente n campioni."""
    if x.shape[-1] >= n:
        return x[..., :n]
    return np.pad(x, ((0, 0), (0, n - x.shape[-1])))


def assign_ab(n: int, seme: int) -> list[bool]:
    """True = il nostro è A. Ripetibile dato il seme."""
    rng = random.Random(seme)
    return [rng.random() < 0.5 for _ in range(n)]


# ---------------------------------------------------------------- separazione e cache

def sorgenti(brano: Path, cache: Path):
    """Ritorna (nomi, array [4, canali, n] normalizzato, mean, std) dalla cache o separando."""
    npy, meta = cache / "sorgenti.npy", cache / "meta.npz"
    if npy.exists() and meta.exists():
        m = np.load(meta, allow_pickle=False)
        print("Uso le sorgenti in cache (salto la separazione).")
        return list(m["nomi"]), np.load(npy), float(m["mean"]), float(m["std"])

    import torch
    from stem_splitter.audio import load_audio
    from stem_splitter.separator import QUALITIES, Separator

    sep = Separator()
    q = QUALITIES["standard"]
    nome, shifts = q.plan(False)
    print(f"Carico {nome} e separo (dispositivo: {sep.info.device}); può volerci qualche minuto…")
    model = sep.load_model(nome)
    wav = torch.from_numpy(load_audio(brano, model.samplerate, model.audio_channels))
    ref = wav.mean(0)
    mean, std = ref.mean(), ref.std()
    std = std if std > 1e-8 else torch.tensor(1.0)  # stessa normalizzazione dell'app
    out = sep._run(model, (wav - mean) / std, shifts, q.overlap, lambda p, m: None)
    arr = out.numpy().astype(np.float32)
    cache.mkdir(parents=True, exist_ok=True)
    np.save(npy, arr)
    np.savez(meta, nomi=np.array(model.sources), mean=float(mean), std=float(std))
    return list(model.sources), arr, float(mean), float(std)


# ---------------------------------------------------------------- motori

def rubberband_exe() -> str:
    exe = shutil.which("rubberband")
    if not exe:
        print("Rubber Band non è installato (serve solo per questo test).\n"
              "  Linux (Debian/Ubuntu):  sudo apt install rubberband-cli\n"
              "  macOS (Homebrew):       brew install rubberband", file=sys.stderr)
        sys.exit(1)
    return exe


def run_rubberband(exe: str, audio: np.ndarray, semitoni: int, tempo: float, formanti: bool) -> np.ndarray:
    from stem_splitter.audio import load_audio, save_audio
    with tempfile.TemporaryDirectory() as tmp:
        src, dst = Path(tmp) / "in.wav", Path(tmp) / "out.wav"
        save_audio(audio, src, SR, "wav", bit_depth="32f")
        cmd = [exe, "-3", "-q", "-p", str(semitoni), "-T", str(tempo)]
        if formanti:
            cmd.append("--formant")
        subprocess.run([*cmd, str(src), str(dst)], check=True, capture_output=True)
        return load_audio(dst, SR, audio.shape[0])


def nostro(nomi, srcs, mean, std, materiale, semitoni, tempo, a, b):
    from stem_splitter import stretch as st
    if materiale == "voce":
        i = nomi.index("vocals")
        return st.stretch(np.ascontiguousarray(srcs[i, :, a:b]), SR, semitoni, tempo, "vocals") * std + mean
    tot = None
    for i, n in enumerate(nomi):  # come nel prodotto: profilo per sorgente, poi somma
        y = st.stretch(np.ascontiguousarray(srcs[i, :, a:b]), SR, semitoni, tempo, st.profile_for(n))
        tot = y if tot is None else tot + y
    return tot * std + mean


def materiale_grezzo(nomi, srcs, mean, std, materiale, a, b):
    if materiale == "voce":
        return srcs[nomi.index("vocals"), :, a:b] * std + mean
    return srcs[:, :, a:b].sum(0) * std + mean


# ---------------------------------------------------------------- principale

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("brano", type=Path)
    ap.add_argument("uscita", type=Path)
    ap.add_argument("--inizio", type=float, default=45.0, help="secondi di inizio dell'estratto (default 45)")
    ap.add_argument("--durata", type=float, default=20.0, help="durata dell'estratto in secondi (default 20)")
    ap.add_argument("--seme", type=int, default=None, help="seme per mescolare A/B (default casuale)")
    ap.add_argument("--riusa", action="store_true", help="riusa le sorgenti in cache (è comunque automatico)")
    args = ap.parse_args()

    exe = rubberband_exe()
    from stem_splitter import stretch as st
    if not st.available():
        sys.exit("Libreria nativa non compilata: vedi scripts/ (build della libreria bs_stretch).")

    out = args.uscita
    out.mkdir(parents=True, exist_ok=True)
    nomi, srcs, mean, std = sorgenti(args.brano, out / "_cache")
    n_tot = srcs.shape[-1]
    inizio = max(0.0, min(args.inizio, n_tot / SR - args.durata))
    seme = args.seme if args.seme is not None else random.SystemRandom().randrange(1, 10**6)
    nostro_A = assign_ab(len(MATERIALI) * len(CASI), seme)

    righe_chiave, righe_istr, report = [f"Seme: {seme}", ""], [], []
    k = 0
    for materiale in MATERIALI:
        for desc, semitoni, tempo in CASI:
            k += 1
            # finestra sorgente con contesto; stesso intervallo per entrambi i motori
            a = max(0, int((inizio - MARGINE_S) * tempo * SR))
            b = min(n_tot, int((inizio + args.durata + MARGINE_S) * tempo * SR))
            ours = nostro(nomi, srcs, mean, std, materiale, semitoni, tempo, a, b)
            raw = materiale_grezzo(nomi, srcs, mean, std, materiale, a, b)
            theirs = fit_length(run_rubberband(exe, raw, semitoni, tempo, materiale == "voce"),
                                ours.shape[-1])
            off = round(inizio * SR - a / tempo)  # posizione di "inizio" nel tempo di uscita
            n = int(args.durata * SR)
            ours, theirs = fade(ours[:, off:off + n]), fade(theirs[:, off:off + n])
            ours, theirs = match_pair(ours, theirs)
            primo, secondo = (ours, theirs) if nostro_A[k - 1] else (theirs, ours)
            from stem_splitter.audio import save_audio
            nome = f"coppia-{k:02d}"
            for lettera, x in (("A", primo), ("B", secondo)):
                save_audio(x, out / f"{nome}-{lettera}.wav", SR, "wav", bit_depth="16")
            etichetta = f"{materiale}, {desc}"
            righe_istr.append(f"{nome}: {etichetta}")
            righe_chiave.append(f"{nome}: nostro = {'A' if nostro_A[k - 1] else 'B'}  ({etichetta})")
            report.append(f"{nome} {etichetta}: {ours.shape[-1] / SR:.2f} s")
            print(report[-1])

    (out / "CHIAVE.txt").write_text("\n".join(righe_chiave) + "\n", encoding="utf-8")
    (out / "ISTRUZIONI.txt").write_text(
        "TEST CIECO A/B\n\n"
        "Ogni coppia ha due file (A e B): lo stesso estratto elaborato da due motori diversi, "
        "con volume allineato. Non sai quale è il nostro.\n"
        "Per ogni coppia ascolta A e B (anche in cuffia) e scrivi in scheda.txt quale preferisci, "
        "oppure \"pari\" se non senti differenze. Aggiungi una nota se senti artefatti "
        "(gorgoglio, eco, voce metallica, colpi \"smussati\").\n\n"
        "Casi:\n" + "\n".join(righe_istr) + "\n", encoding="utf-8")
    scheda = ["SCHEDA RISPOSTE (scrivi A, B oppure pari)", ""]
    scheda += [f"{r.split(':')[0]} ({r.split(': ', 1)[1]}): ____   note: " for r in righe_istr]
    (out / "scheda.txt").write_text("\n".join(scheda) + "\n", encoding="utf-8")

    with zipfile.ZipFile(out / "coppie.zip", "w", zipfile.ZIP_STORED) as z:
        for f in sorted(out.glob("coppia-*.wav")) + [out / "ISTRUZIONI.txt", out / "scheda.txt"]:
            z.write(f, f.name)
    print(f"\nFatto: {out}  (CHIAVE.txt resta separata, non è nello zip)")


if __name__ == "__main__":
    main()
