"""Helper dello strumento di test cieco (senza Rubber Band né modello)."""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import ab_test  # noqa: E402


def test_match_pair_stesso_rms_e_nessun_clip():
    rng = np.random.default_rng(0)
    a = (rng.standard_normal((2, 44100)) * 0.1).astype(np.float32)
    b = (rng.standard_normal((2, 44100)) * 0.5).astype(np.float32)
    x, y = ab_test.match_pair(a, b)
    assert abs(20 * np.log10(ab_test.rms(x) / ab_test.rms(y))) < 1e-3
    assert max(np.abs(x).max(), np.abs(y).max()) <= ab_test.HEADROOM + 1e-6


def test_assign_ab_ripetibile():
    assert ab_test.assign_ab(10, 7) == ab_test.assign_ab(10, 7)


def test_fit_length_e_fade():
    x = np.ones((2, 1000), dtype=np.float32)
    assert ab_test.fit_length(x, 1010).shape[-1] == 1010
    assert ab_test.fit_length(x, 990).shape[-1] == 990
    f = ab_test.fade(x)
    assert f[0, 0] == 0 and f[0, -1] == 0 and f[0, 500] == 1
