"""Tonalità e velocità per sorgente, con Signalsmith Stretch (libreria nativa).

Senza import pesanti: solo ctypes e numpy. Se la libreria non è stata
compilata, `available()` ritorna False (nessuna eccezione all'import).
"""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path

import numpy as np

PROFILES = {"mix": 0, "vocals": 1, "drums": 2, "tonal": 3}

MIN_SEMITONES, MAX_SEMITONES = -12, 12
MIN_TEMPO, MAX_TEMPO = 0.5, 1.5

_lib = None


def profile_for(source: str) -> str:
    if source in ("vocals", "drums"):
        return source
    return "tonal"


def is_identity(semitones: int, tempo: float) -> bool:
    return semitones == 0 and tempo == 1.0


def library_path() -> Path:
    # Funziona sia in sviluppo sia in PyInstaller (stem_splitter/ sotto _MEIPASS).
    if sys.platform == "win32":
        name = "bs_stretch.dll"
    elif sys.platform == "darwin":
        name = "libbs_stretch.dylib"
    else:
        name = "libbs_stretch.so"
    return Path(__file__).parent / "_native" / name


def _load():
    global _lib
    if _lib is None:
        lib = ctypes.CDLL(str(library_path()))
        lib.bs_process.restype = ctypes.c_int
        lib.bs_process.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int64, ctypes.c_double,
            ctypes.c_double, ctypes.c_double, ctypes.c_int,
            ctypes.c_void_p, ctypes.c_int64,
        ]
        _lib = lib
    return _lib


def available() -> bool:
    try:
        _load()
        return True
    except OSError:
        return False


def stretch(audio: np.ndarray, samplerate: int, semitones: int, tempo: float,
            profile: str = "mix") -> np.ndarray:
    """audio float32 [canali, n] -> float32 [canali, round(n / tempo)]."""
    if (not isinstance(semitones, (int, np.integer)) or isinstance(semitones, bool)
            or not MIN_SEMITONES <= semitones <= MAX_SEMITONES):
        raise ValueError(f"tonalità non valida: {semitones} (interi da -12 a +12)")
    if not MIN_TEMPO <= tempo <= MAX_TEMPO:
        raise ValueError(f"velocità non valida: {tempo} (da 0.50 a 1.50)")
    if profile not in PROFILES:
        raise ValueError(f"profilo sconosciuto: {profile}")
    if is_identity(semitones, tempo):
        return audio

    channels, n = audio.shape
    out_frames = round(n / tempo)
    if n == 0 or out_frames == 0:
        return np.zeros((channels, out_frames), dtype=np.float32)

    lib = _load()
    inter = np.ascontiguousarray(audio.T, dtype=np.float32)  # interleaved [n, canali]
    out = np.empty((out_frames, channels), dtype=np.float32)
    rc = lib.bs_process(
        inter.ctypes.data, channels, n, float(samplerate), float(semitones),
        float(tempo), PROFILES[profile], out.ctypes.data, out_frames,
    )
    if rc != 0:
        raise RuntimeError(f"bs_stretch ha fallito (codice {rc})")
    return np.ascontiguousarray(out.T)
