"""Test del motore tonalità/velocità (Signalsmith Stretch via libreria nativa)."""

import numpy as np
import pytest

from stem_splitter.stretch import available, stretch

pytestmark = pytest.mark.skipif(not available(), reason="libreria nativa non compilata")

SR = 44100


def sine(f, sec=3.0, ch=2):
    t = np.arange(int(SR * sec)) / SR
    return np.tile(0.3 * np.sin(2 * np.pi * f * t), (ch, 1)).astype(np.float32)


def peak_hz(x):
    s = np.abs(np.fft.rfft(x[0] * np.hanning(x.shape[1])))
    return np.argmax(s) * SR / x.shape[1]


def test_identity_is_untouched():
    x = sine(440)
    assert stretch(x, SR, 0, 1.0) is x


@pytest.mark.parametrize("tempo", [0.5, 0.8, 1.2, 1.5])
def test_length_exact(tempo):
    assert stretch(sine(440), SR, 0, tempo).shape == (2, round(SR * 3 / tempo))


@pytest.mark.parametrize("st", [-12, -3, 2, 5, 12])
def test_pitch_shift_tonal(st):
    out = stretch(sine(440), SR, st, 1.0, "tonal")
    assert abs(peak_hz(out) / (440 * 2 ** (st / 12)) - 1) < 0.01


def test_drums_ignore_pitch():
    assert abs(peak_hz(stretch(sine(440), SR, 5, 1.0, "drums")) / 440 - 1) < 0.01


def test_vocals_shift_pitch():
    out = stretch(sine(220), SR, 3, 1.0, "vocals")
    assert abs(peak_hz(out) / (220 * 2 ** (3 / 12)) - 1) < 0.01


def test_very_short_input():
    assert stretch(sine(440, 0.2), SR, 4, 0.7).shape == (2, round(SR * 0.2 / 0.7))


def test_silence_and_extremes_finite():
    for st, tp in [(12, 0.5), (-12, 1.5)]:
        assert np.isfinite(stretch(np.zeros((2, SR), np.float32), SR, st, tp)).all()
        assert np.isfinite(stretch(sine(80), SR, st, tp)).all()


@pytest.mark.parametrize("st,tp", [(13, 1.0), (0, 0.49), (0, 1.51), (1.5, 1.0)])
def test_out_of_range(st, tp):
    pytest.raises(ValueError, stretch, sine(440), SR, st, tp)


@pytest.mark.parametrize("tempo", [0.5, 0.8, 1.25, 1.5])
def test_transient_stays_aligned(tempo):
    # un click a 1,0 s deve comparire a 1,0 / velocità, senza ritardo del motore
    x = np.zeros((2, SR * 3), np.float32)
    x[:, SR] = 1.0
    out = stretch(x, SR, 0, tempo)
    pos = np.argmax(np.abs(out[0]))
    assert abs(pos - SR / tempo) < 0.005 * SR  # entro 5 ms


def vowel(f0, sec=2.0):
    """Vocale sintetica: armoniche di f0 pesate da un inviluppo con 4 formanti e pendenza."""
    t = np.arange(int(SR * sec)) / SR
    formants = [(700, 110), (1220, 120), (2600, 160), (3300, 200)]

    def env(f):
        peaks = sum(1 / np.sqrt(1 + ((f - fc) / bw) ** 2) for fc, bw in formants)
        return peaks * (1 / np.sqrt(1 + (f / 400) ** 2) + 0.05)

    x = sum(env(k * f0) * np.sin(2 * np.pi * k * f0 * t) for k in range(1, int(8000 / f0)))
    return np.tile(0.1 * x / np.abs(x).max(), (2, 1)).astype(np.float32), env


def envelope_error_db(y, f0, env):
    """Scarto RMS (dB) tra le armoniche dell'uscita e l'inviluppo originale, a guadagno tolto."""
    seg = y[0, SR // 2:SR // 2 + SR]
    spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
    fr = np.fft.rfftfreq(len(seg), 1 / SR)
    ks = np.arange(1, int(4500 / f0))
    amps = np.array([spec[(fr > (k - 0.3) * f0) & (fr < (k + 0.3) * f0)].max() for k in ks])
    d = 20 * np.log10(amps) - 20 * np.log10(env(ks * f0))
    d -= d.mean()
    return float(np.sqrt(np.mean(d ** 2)))


@pytest.mark.parametrize("f0", [180, 300])
@pytest.mark.parametrize("st", [-3, 5])
def test_vocals_keep_formants(f0, st):
    # i formanti restano dove sono: le nuove armoniche seguono l'inviluppo originale
    x, env = vowel(f0)
    out = stretch(x, SR, st, 1.0, "vocals")
    assert envelope_error_db(out, f0 * 2 ** (st / 12), env) < 2.0


def noise_bursts():
    rng = np.random.default_rng(0)
    x = np.zeros(SR * 3)
    t = np.arange(int(0.2 * SR)) / SR
    onsets = [0.5, 1.2, 1.9, 2.5]
    for o in onsets:
        s = int(o * SR)
        x[s:s + len(t)] += rng.standard_normal(len(t)) * np.exp(-t / 0.03)
    return np.tile(0.2 * x, (2, 1)).astype(np.float32), onsets


def worst_pre_echo_db(y, onsets, tempo):
    """Energia sopra 1 kHz tra 40 e 8 ms prima di ogni colpo, rispetto ai 20 ms dopo (dB)."""
    spec = np.fft.rfft(y[0])
    spec[np.fft.rfftfreq(y.shape[1], 1 / SR) < 1000] = 0
    h = np.fft.irfft(spec, y.shape[1])
    worst = -np.inf
    for o in onsets:
        c = int(o / tempo * SR)
        pre = h[c - int(0.04 * SR):c - int(0.008 * SR)]
        post = h[c:c + int(0.02 * SR)]
        worst = max(worst, 10 * np.log10(np.mean(pre ** 2) / np.mean(post ** 2)))
    return worst


@pytest.mark.parametrize("profile,limit", [("drums", -33), ("tonal", -30), ("vocals", -30)])
def test_slowdown_limits_pre_echo(profile, limit):
    # rallentando, i colpi non devono "anticiparsi" (prima delle migliorie: -28 dB)
    x, onsets = noise_bursts()
    out = stretch(x, SR, 0, 0.8, profile)
    assert worst_pre_echo_db(out, onsets, 0.8) < limit
