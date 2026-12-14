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
