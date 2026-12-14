"""Test end-to-end con un HTDemucs piccolo a pesi casuali (nessun download richiesto)."""

import os
import re
import sys
import time
from pathlib import Path

import numpy as np
import pytest
import torch

import subprocess

from stem_splitter.audio import ffmpeg_exe, load_audio, probe_samplerate, save_audio
from stem_splitter.jobs import JobCancelled
from stem_splitter.separator import DEFAULT_STEM, STEM_OPTIONS, Separator, model_name_for

SR = 44100


class FakeSeparator(Separator):
    def load_model(self, name):
        if name not in self._models:
            from demucs.apply import BagOfModels
            from demucs.htdemucs import HTDemucs

            sources = ["drums", "bass", "other", "vocals"]
            if name == "htdemucs_6s":
                sources += ["guitar", "piano"]
            torch.manual_seed(0)
            m = HTDemucs(sources, channels=8, t_layers=1, segment=4)
            self._models[name] = BagOfModels([m]).eval()
        return self._models[name]


@pytest.fixture(scope="module")
def song(tmp_path_factory) -> Path:
    t = np.arange(int(SR * 6)) / SR
    sig = 0.3 * np.sin(2 * np.pi * 220 * t) + 0.1 * np.random.default_rng(0).standard_normal(t.size)
    wav = np.stack([sig, sig * 0.8]).astype(np.float32)
    return save_audio(wav, tmp_path_factory.mktemp("in") / "song", SR, "mp3")


def test_model_choice():
    assert DEFAULT_STEM == "vocals_drums"
    assert model_name_for("vocals", "standard") == "htdemucs"
    assert model_name_for("vocals", "high") == "htdemucs_ft"
    assert model_name_for("vocals", "max") == "htdemucs_ft"
    assert model_name_for("guitar", "high") == "htdemucs_6s"


def test_quality_levels_differ_for_six_stems():
    from stem_splitter.separator import QUALITIES

    six = [QUALITIES[k].plan(True) for k in ("standard", "high", "max")]
    assert len(set(six)) == 3  # ogni livello cambia davvero qualcosa anche con chitarra/piano
    assert [round(QUALITIES[k].cost(False)) for k in ("standard", "high", "max")] == [1, 4, 12]


@pytest.mark.parametrize("ext,args", [
    (".mp4", ["-f", "lavfi", "-i", "color=c=black:s=64x64:d=3", "-c:v", "libx264", "-c:a", "aac", "-shortest"]),
    (".aac", ["-c:a", "aac"]),
    (".m4a", ["-c:a", "aac"]),
    (".wav", ["-ar", "96000", "-c:a", "pcm_s24le"]),
    (".flac", []),
    (".ogg", ["-c:a", "libvorbis"]),
    (".aiff", []),
])
def test_input_formats(song, tmp_path, ext, args):
    """Accetta qualsiasi file audio/video leggibile da ffmpeg (da un video prende l'audio)."""
    out = tmp_path / f"in{ext}"
    # l'input video (lavfi) va prima delle opzioni di codifica
    video = args[:6] if args[:2] == ["-f", "lavfi"] else []
    rest = args[6:] if video else args
    subprocess.run([ffmpeg_exe(), "-v", "error", "-y", "-i", str(song), *video,
                    "-map", "0:a", *(["-map", "1:v"] if video else []), *rest, str(out)], check=True)
    wav = load_audio(out, SR)
    assert wav.shape[0] == 2 and wav.shape[1] > SR * 2.5


def test_video_without_audio_is_rejected(tmp_path):
    out = tmp_path / "mute.mp4"
    subprocess.run([ffmpeg_exe(), "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=1",
                    "-c:v", "libx264", str(out)], check=True)
    with pytest.raises(ValueError, match="traccia audio"):
        load_audio(out, SR)


@pytest.mark.parametrize("fmt,rate,bits,codec", [
    ("wav", 44100, "16", "pcm_s16le"),
    ("wav", 48000, "24", "pcm_s24le"),
    ("wav", 96000, "32f", "pcm_f32le"),
    ("flac", 96000, "24", "flac"),
    ("mp3", 48000, "24", "mp3"),
])
def test_output_rate_and_depth(song, tmp_path, fmt, rate, bits, codec):
    wav = load_audio(song, SR)
    path = save_audio(wav, tmp_path / "x", SR, fmt, out_samplerate=rate, bit_depth=bits)
    info = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", str(path)], capture_output=True, text=True).stderr
    assert f"{rate} Hz" in info and codec in info
    back = load_audio(path, SR)
    assert abs(back.shape[1] - wav.shape[1]) < SR * 0.06  # durata invariata dopo il ricampionamento
    assert probe_samplerate(path) == rate


def test_mp3_96k_rejected(song, tmp_path):
    with pytest.raises(ValueError, match="48 kHz"):
        save_audio(load_audio(song, SR), tmp_path / "x", SR, "mp3", out_samplerate=96000)


def test_audio_roundtrip(song, tmp_path):
    wav = load_audio(song, SR)
    assert wav.shape[0] == 2 and abs(wav.shape[1] - 6 * SR) < SR * 0.1
    for fmt in ("wav", "flac", "mp3"):
        assert save_audio(wav, tmp_path / "x", SR, fmt).stat().st_size > 1000


@pytest.mark.parametrize("stem", list(STEM_OPTIONS))
def test_separate(song, tmp_path, stem):
    sep = FakeSeparator("cpu")
    steps = []
    out = sep.separate(song, tmp_path, stem=stem, fmt="wav", progress=lambda p, m: steps.append(p))
    assert list(out) == STEM_OPTIONS[stem].names
    for path in out.values():
        data = load_audio(path, SR)
        assert abs(data.shape[1] - 6 * SR) < SR * 0.1
    assert steps == sorted(steps) and steps[-1] == 1.0 and len(steps) > 4


def test_complement_is_sum_of_other_stems(song, tmp_path, monkeypatch):
    """"strumentale" = somma di tutti gli stem tranne la voce."""
    sep = FakeSeparator("cpu")
    model = sep.load_model("htdemucs")
    levels = {"drums": 0.1, "bass": 0.2, "other": 0.05, "vocals": 0.3}

    def fake_run(model_, mix, shifts, overlap, report):
        return torch.stack([torch.full_like(mix, levels[s]) for s in model.sources])

    monkeypatch.setattr(sep, "_run", fake_run)
    out = sep.separate(song, tmp_path, stem="vocals", fmt="wav", bit_depth="32f")
    mix = load_audio(song, SR)
    std = mix.mean(0).std()
    mean = mix.mean(0).mean()
    inst = load_audio(out["instrumental"], SR)
    expected = (levels["drums"] + levels["bass"] + levels["other"]) * std + mean
    assert np.allclose(inst, expected, atol=1e-3)


def test_default_split_is_vocals_drums_instrumental(song, tmp_path, monkeypatch):
    sep = FakeSeparator("cpu")
    model = sep.load_model("htdemucs")
    levels = {"drums": 0.1, "bass": 0.2, "other": 0.05, "vocals": 0.3}
    monkeypatch.setattr(sep, "_run", lambda m, mix, sh, ov, r: torch.stack(
        [torch.full_like(mix, levels[s]) for s in model.sources]))
    out = sep.separate(song, tmp_path, fmt="wav", bit_depth="32f")
    assert list(out) == ["vocals", "drums", "instrumental"]
    mix = load_audio(song, SR)
    std, mean = mix.mean(0).std(), mix.mean(0).mean()
    inst = load_audio(out["instrumental"], SR)
    assert np.allclose(inst, (0.2 + 0.05) * std + mean, atol=1e-3)  # basso + altro


def test_mid_side(song, tmp_path):
    sep = FakeSeparator("cpu")
    out = sep.separate(song, tmp_path, stem="vocals", fmt="wav", bit_depth="32f", midside="stems")
    assert list(out) == ["vocals", "instrumental", "vocals_mid", "vocals_side",
                         "instrumental_mid", "instrumental_side", "mix_mid", "mix_side"]
    for name in ("vocals", "instrumental"):
        lr = load_audio(out[name], SR)
        mid, side = load_audio(out[f"{name}_mid"], SR, 1)[0], load_audio(out[f"{name}_side"], SR, 1)[0]
        assert np.allclose(mid + side, lr[0], atol=1e-5)  # L = M + S
        assert np.allclose(mid - side, lr[1], atol=1e-5)  # R = M - S
    mix = load_audio(song, SR)
    mix_side = load_audio(out["mix_side"], SR, 1)[0]
    assert np.allclose(mix_side, (mix[0] - mix[1]) / 2, atol=1e-5)

    only_mix = sep.separate(song, tmp_path / "b", stem="vocals", midside="mix")
    assert list(only_mix) == ["vocals", "instrumental", "mix_mid", "mix_side"]


def test_api(song, tmp_path):
    from fastapi.testclient import TestClient

    from stem_splitter.server import create_app

    client = _local_client(create_app(FakeSeparator("cpu"), tmp_path / "jobs"), headers={"X-Stem-Splitter": "1"})
    info = client.get("/api/info").json()
    assert info["device"] == "cpu" and "vocals" in [s["key"] for s in info["stems"]]
    assert client.get("/").status_code == 200

    with open(song, "rb") as f:
        r = client.post("/api/jobs", files={"file": ("My Song.mp3", f, "audio/mpeg")},
                        data={"stem": "drums", "format": "flac", "samplerate": "96000",
                              "bit_depth": "24", "midside": "mix"})
    assert r.status_code == 200, r.text
    job_id = r.json()["id"]
    for _ in range(300):
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("done", "error"):
            break
        time.sleep(0.1)
    assert job["status"] == "done", job
    assert [s["name"] for s in job["stems"]] == ["drums", "no_drums", "mix_mid", "mix_side"]
    assert job["samplerate"] == 96000
    r = client.get(job["stems"][0]["url"])
    assert r.status_code == 200 and r.headers["content-type"] == "audio/flac"
    assert 'My%20Song%20-%20drums.flac' in r.headers["content-disposition"]
    r = client.get(f"/api/jobs/{job_id}/zip")
    assert r.status_code == 200 and r.content[:2] == b"PK"
    assert client.delete(f"/api/jobs/{job_id}").status_code == 200
    assert client.get(f"/api/jobs/{job_id}").status_code == 404

    r = client.post("/api/jobs", files={"file": ("a.mp3", b"x", "audio/mpeg")},
                    data={"format": "mp3", "samplerate": "96000"})
    assert r.status_code == 400 and "48 kHz" in r.json()["detail"]
    assert client.post("/api/jobs", files={"file": ("a.mp3", b"x")}, data={"samplerate": "22050"}).status_code == 400
    assert client.post("/api/jobs", files={"file": ("a.mp3", b"x")}, data={"quality": "ultra"}).status_code == 400

    bad = client.post("/api/jobs", files={"file": ("x.mp3", b"not audio", "audio/mpeg")})
    assert bad.status_code == 200
    for _ in range(100):
        job = client.get(f"/api/jobs/{bad.json()['id']}").json()
        if job["status"] in ("done", "error"):
            break
        time.sleep(0.1)
    assert job["status"] == "error"


# --- regressioni dalla code review -------------------------------------------------------


def _const_run(model, levels):
    return lambda m, mix, sh, ov, r: torch.stack([mix * levels[s] for s in model.sources])


def test_common_gain_keeps_stems_and_mid_side_consistent(song, tmp_path, monkeypatch):
    """Con uscita intera, un solo guadagno per tutti i file: le somme e M/S restano valide."""
    sep = FakeSeparator("cpu")
    model = sep.load_model("htdemucs")
    # stem molto forti: senza guadagno comune il clipping/normalizzazione per file è certo
    levels = {"drums": 3.0, "bass": 2.0, "other": 1.0, "vocals": 0.5}
    monkeypatch.setattr(sep, "_run", _const_run(model, levels))
    out = sep.separate(song, tmp_path, stem="vocals", fmt="wav", bit_depth="24", midside="stems")
    v, i = load_audio(out["vocals"], SR), load_audio(out["instrumental"], SR)
    assert np.abs(i).max() < 1.0 and np.abs(v).max() < 1.0
    # rapporto tra stem invariato (3+2+1 = 6 volte la voce)
    ratio = np.abs(i).max() / np.abs(v).max()
    assert abs(ratio - 12.0) < 0.05, ratio
    mid = load_audio(out["instrumental_mid"], SR, 1)[0]
    side = load_audio(out["instrumental_side"], SR, 1)[0]
    assert np.allclose(mid + side, i[0], atol=1e-4) and np.allclose(mid - side, i[1], atol=1e-4)


def test_float_output_keeps_original_level(song, tmp_path, monkeypatch):
    sep = FakeSeparator("cpu")
    model = sep.load_model("htdemucs")
    monkeypatch.setattr(sep, "_run", _const_run(model, {"drums": 3.0, "bass": 0, "other": 0, "vocals": 0}))
    out = sep.separate(song, tmp_path, stem="drums", fmt="wav", bit_depth="32f")
    assert np.abs(load_audio(out["drums"], SR)).max() > 1.0  # il float conserva gli over


@pytest.mark.parametrize("rate", [48000, 96000])
def test_no_clipping_after_resampling(tmp_path, monkeypatch, rate):
    """Un'onda quadra quasi a fondo scala genera over inter-campione nel ricampionamento."""
    t = np.arange(SR * 3) / SR
    sq = (0.999 * np.sign(np.sin(2 * np.pi * 997 * t))).astype(np.float32)
    src = save_audio(np.stack([sq, sq]), tmp_path / "sq", SR, "wav", bit_depth="32f")
    sep = FakeSeparator("cpu")
    model = sep.load_model("htdemucs")
    levels = {"drums": 0, "bass": 0, "other": 0, "vocals": 1.0}
    monkeypatch.setattr(sep, "_run", _const_run(model, levels))
    out = sep.separate(src, tmp_path / "o", stem="vocals", fmt="wav", samplerate=rate, bit_depth="24")
    raw = subprocess.run([ffmpeg_exe(), "-v", "error", "-i", str(out["vocals"]), "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    peak = np.abs(np.frombuffer(raw, np.float32)).max()
    assert peak < 0.9999, peak  # nessun campione bloccato a fondo scala


def _wait(client, job_id, statuses=("done", "error"), timeout=30):
    for _ in range(int(timeout * 10)):
        r = client.get(f"/api/jobs/{job_id}")
        if r.status_code == 404 or r.json()["status"] in statuses:
            return r
        time.sleep(0.1)
    raise AssertionError("timeout")


def test_zip_is_written_to_disk_not_memory(song, tmp_path):
    from fastapi.testclient import TestClient

    from stem_splitter.server import create_app

    client = _local_client(create_app(FakeSeparator("cpu"), tmp_path / "jobs"), headers={"X-Stem-Splitter": "1"})
    with open(song, "rb") as f:
        job_id = client.post("/api/jobs", files={"file": ("s.mp3", f)}).json()["id"]
    _wait(client, job_id)
    r = client.get(f"/api/jobs/{job_id}/zip")
    assert r.status_code == 200 and r.content[:2] == b"PK"
    assert list((tmp_path / "jobs" / job_id).glob("*.zip"))  # file su disco, riusato


def test_old_job_dirs_are_purged(tmp_path):
    import os

    from stem_splitter.jobs import JobManager

    work = tmp_path / "jobs"
    old, new = work / "a1b2c3d4e5f6", work / "0f9e8d7c6b5a"
    old.mkdir(parents=True)
    new.mkdir()
    (old / "input.mp3").write_bytes(b"x")
    past = time.time() - 3 * 24 * 3600
    os.utime(old, (past, past))
    JobManager(FakeSeparator("cpu"), work, ttl_hours=24)
    assert not old.exists() and new.exists()


class SlowSeparator(FakeSeparator):
    def _run(self, model, mix, shifts, overlap, report):
        for i in range(200):
            time.sleep(0.05)
            report(0.08 + 0.004 * i, "lento")
        return torch.stack([mix] * len(model.sources))


def test_delete_cancels_running_job(song, tmp_path):
    from fastapi.testclient import TestClient

    from stem_splitter.server import create_app

    work = tmp_path / "jobs"
    client = _local_client(create_app(SlowSeparator("cpu"), work), headers={"X-Stem-Splitter": "1"})
    with open(song, "rb") as f:
        slow = client.post("/api/jobs", files={"file": ("a.mp3", f)}).json()["id"]
    with open(song, "rb") as f:
        nxt = client.post("/api/jobs", files={"file": ("b.mp3", f)}).json()["id"]
    _wait(client, slow, statuses=("running",))
    time.sleep(0.3)
    start = time.time()
    assert client.delete(f"/api/jobs/{slow}").status_code == 200
    # il lavoro successivo parte subito invece di aspettare i ~10 s del primo
    _wait(client, nxt, statuses=("running", "done"), timeout=5)
    assert time.time() - start < 3
    for _ in range(30):
        if not (work / slow).exists():
            break
        time.sleep(0.1)
    assert not (work / slow).exists()


def test_mutating_requests_need_app_header(song, tmp_path):
    """Un altro sito non può caricare file o chiudere l'app (serve un header non semplice)."""
    from fastapi.testclient import TestClient

    from stem_splitter.server import create_app

    closed = []
    client = _local_client(create_app(FakeSeparator("cpu"), tmp_path / "jobs", on_shutdown=lambda: closed.append(1)))
    with open(song, "rb") as f:
        assert client.post("/api/jobs", files={"file": ("a.mp3", f)}).status_code == 403
    assert client.post("/api/shutdown").status_code == 403
    assert client.delete("/api/jobs/x").status_code == 403
    assert not closed and client.get("/api/info").json()["can_shutdown"] is True
    assert client.post("/api/shutdown", headers={"X-Stem-Splitter": "1"}).status_code == 200
    assert closed == [1]


def test_shutdown_unavailable_without_launcher(tmp_path):
    from fastapi.testclient import TestClient

    from stem_splitter.server import create_app

    client = _local_client(create_app(FakeSeparator("cpu"), tmp_path / "jobs"), headers={"X-Stem-Splitter": "1"})
    assert client.get("/api/info").json()["can_shutdown"] is False
    assert client.post("/api/shutdown").status_code == 404


def test_app_self_test():
    """Lo stesso controllo che la CI esegue sugli installer, qui senza congelamento."""
    from stem_splitter.app import self_test

    assert self_test() == 0


# --- revisione di sicurezza ---------------------------------------------------------------


def _local_client(app, **kw):
    from fastapi.testclient import TestClient

    kw.setdefault("base_url", "http://127.0.0.1:8765")
    return TestClient(app, **kw)


@pytest.mark.parametrize("host", ["evil.example:8765", "evil.example", "192.168.1.20:8765", "127.0.0.1.evil.example"])
def test_dns_rebinding_hosts_are_rejected(tmp_path, host):
    """Un dominio che punta a 127.0.0.1 (DNS rebinding) non deve poter usare l'API."""
    from stem_splitter.server import create_app

    closed = []
    c = _local_client(create_app(FakeSeparator("cpu"), tmp_path / "jobs", on_shutdown=lambda: closed.append(1)),
                      headers={"X-Stem-Splitter": "1", "Host": host})
    assert c.get("/api/jobs").status_code == 400
    assert c.get("/").status_code == 400
    assert c.post("/api/shutdown").status_code == 400
    assert not closed


@pytest.mark.parametrize("host", ["127.0.0.1:8765", "localhost:8765", "[::1]:8765", "localhost", "LOCALHOST:8765"])
def test_local_hosts_are_accepted(tmp_path, host):
    from stem_splitter.server import create_app

    c = _local_client(create_app(FakeSeparator("cpu"), tmp_path / "jobs"), headers={"Host": host})
    assert c.get("/api/info").status_code == 200


def test_explicit_lan_host_can_be_allowed(tmp_path):
    from stem_splitter.server import create_app

    app = create_app(FakeSeparator("cpu"), tmp_path / "jobs", allowed_hosts=["192.168.1.20"])
    assert _local_client(app, headers={"Host": "192.168.1.20:8765"}).get("/api/info").status_code == 200
    assert _local_client(app, headers={"Host": "evil.example"}).get("/api/info").status_code == 400


def test_purge_only_touches_its_own_files(tmp_path):
    """La pulizia automatica non deve cancellare file dell'utente nella stessa cartella."""
    import os

    from stem_splitter.jobs import JobManager

    work = tmp_path / "jobs"
    work.mkdir()
    past = time.time() - 3 * 24 * 3600
    foreign = [work / "tesi.docx", work / "Foto", work / "abcdef"]
    foreign[0].write_text("importante")
    foreign[1].mkdir()
    foreign[2].mkdir()
    ours = [work / "0123456789ab", work / "tmpk3j2h1.upload"]
    ours[0].mkdir()
    ours[1].write_bytes(b"x")
    for p in foreign + ours:
        os.utime(p, (past, past))
    JobManager(FakeSeparator("cpu"), work, ttl_hours=24)
    assert all(p.exists() for p in foreign)
    assert not any(p.exists() for p in ours)


def test_download_names_are_sanitized(song, tmp_path):
    """Nomi con separatori o caratteri speciali non devono diventare percorsi nello zip."""
    import io
    import zipfile

    from stem_splitter.server import create_app

    c = _local_client(create_app(FakeSeparator("cpu"), tmp_path / "jobs"), headers={"X-Stem-Splitter": "1"})
    with open(song, "rb") as f:
        job_id = c.post("/api/jobs", files={"file": ('..\\..\\Start "x"<>|?*:.mp3', f)},
                        data={"stem": "vocals"}).json()["id"]
    _wait(c, job_id)
    names = zipfile.ZipFile(io.BytesIO(c.get(f"/api/jobs/{job_id}/zip").content)).namelist()
    assert names and all(not set('\\/:*?"<>|') & set(n) for n in names), names
    cd = c.get(f"/api/jobs/{job_id}/stems/vocals").headers["content-disposition"]
    assert "%5C" not in cd and "\\" not in cd, cd


# --- Banana Split: cartella di destinazione ---------------------------------------------


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """Nessun test deve toccare la vera cartella dell'utente (impostazioni, Musica)."""
    home = tmp_path / "home"
    (home / "Music").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BANANA_SPLIT_HOME", str(home / ".banana-split"))
    return home


def _app_client(tmp_path, sep=None):
    from stem_splitter.server import create_app

    return _local_client(create_app(sep or FakeSeparator("cpu"), tmp_path / "jobs"),
                         headers={"X-Stem-Splitter": "1"})


def test_settings_default_and_update(tmp_path, _isolated_home):
    c = _app_client(tmp_path)
    s = c.get("/api/settings").json()
    assert s["output_dir"] == str(_isolated_home / "Music" / "Banana Split")
    assert s["output_dir_short"] == "~" + os.sep + os.path.join("Music", "Banana Split")
    assert s["save_to_folder"] is True
    dest = tmp_path / "Stem miei"
    s = c.post("/api/settings", json={"output_dir": str(dest), "save_to_folder": False}).json()
    assert s["output_dir"] == str(dest) and dest.is_dir() and s["save_to_folder"] is False
    assert s["output_dir_short"] == str(dest)  # fuori dalla cartella personale: percorso completo
    # ricordata al riavvio (nuovo server)
    assert _app_client(tmp_path).get("/api/settings").json()["output_dir"] == str(dest)


@pytest.mark.parametrize("bad,msg", [("relativa/cartella", "percorso completo"), ("/non/esiste/proprio", "non esiste"), ("", "Indica")])
def test_settings_reject_bad_paths(tmp_path, bad, msg):
    r = _app_client(tmp_path).post("/api/settings", json={"output_dir": bad})
    assert r.status_code == 400 and msg in r.json()["detail"]


def test_settings_need_app_header(tmp_path):
    from stem_splitter.server import create_app

    c = _local_client(create_app(FakeSeparator("cpu"), tmp_path / "jobs"))
    assert c.post("/api/settings", json={"output_dir": str(tmp_path)}).status_code == 403
    assert c.post("/api/pick-folder").status_code == 403


def test_stems_are_saved_in_chosen_folder(song, tmp_path):
    c = _app_client(tmp_path)
    dest = tmp_path / "uscita"
    c.post("/api/settings", json={"output_dir": str(dest)})
    ids = []
    for _ in range(2):
        with open(song, "rb") as f:
            ids.append(c.post("/api/jobs", files={"file": ("Grazie, Michelina.mp3", f)},
                              data={"save_to_folder": "true", "format": "wav"}).json()["id"])
    jobs = [_wait(c, i).json() for i in ids]
    folders = [Path(j["export_dir"]) for j in jobs]
    assert [f.name for f in folders] == ["Grazie, Michelina - Banana Split", "Grazie, Michelina - Banana Split (2)"]
    assert sorted(p.name for p in folders[0].iterdir()) == [
        "Grazie, Michelina - drums.wav", "Grazie, Michelina - instrumental.wav", "Grazie, Michelina - vocals.wav"]
    assert all(f.parent == dest for f in folders)


def test_no_folder_copy_when_disabled(song, tmp_path):
    c = _app_client(tmp_path)
    c.post("/api/settings", json={"output_dir": str(tmp_path / "uscita")})
    with open(song, "rb") as f:
        job = _wait(c, c.post("/api/jobs", files={"file": ("a.mp3", f)}).json()["id"]).json()
    assert job["status"] == "done" and job["export_dir"] is None
    assert not any((tmp_path / "uscita").iterdir())


def test_export_failure_keeps_job_downloadable(song, tmp_path, monkeypatch):
    from stem_splitter import outputs

    def boom(*a, **k):
        raise OSError("disco pieno")

    monkeypatch.setattr(outputs, "export_stems", boom)
    c = _app_client(tmp_path)
    with open(song, "rb") as f:
        job = _wait(c, c.post("/api/jobs", files={"file": ("a.mp3", f)}, data={"save_to_folder": "true"}).json()["id"]).json()
    assert job["status"] == "done" and "disco pieno" in job["export_error"]
    assert c.get(job["stems"][0]["url"]).status_code == 200


def test_pick_folder_and_reveal(song, tmp_path, monkeypatch):
    from stem_splitter import outputs

    chosen = tmp_path / "scelta"
    chosen.mkdir()
    revealed = []
    c = _app_client(tmp_path)

    monkeypatch.setattr(outputs, "pick_folder", lambda initial=None: chosen)
    assert c.post("/api/pick-folder").json()["output_dir"] == str(chosen)
    monkeypatch.setattr(outputs, "pick_folder", lambda initial=None: None)
    r = c.post("/api/pick-folder").json()
    assert r["cancelled"] is True and r["output_dir"] == str(chosen)

    def unavailable(initial=None):
        raise outputs.PickerUnavailable("niente finestra")

    monkeypatch.setattr(outputs, "pick_folder", unavailable)
    assert c.post("/api/pick-folder").status_code == 501

    monkeypatch.setattr(outputs, "reveal", lambda p: revealed.append(p))
    with open(song, "rb") as f:
        job = _wait(c, c.post("/api/jobs", files={"file": ("b.mp3", f)}, data={"save_to_folder": "true"}).json()["id"]).json()
    assert c.post(f"/api/jobs/{job['id']}/reveal").status_code == 200
    assert revealed == [Path(job["export_dir"])] and revealed[0].parent == chosen


def test_picker_commands_by_platform(monkeypatch, tmp_path):
    """Il comando della finestra di sistema passa il percorso come argomento, mai dentro lo script."""
    from stem_splitter import outputs

    tricky = tmp_path / 'cartella "strana" $(rm -rf)'
    monkeypatch.setattr(outputs.sys, "platform", "darwin")
    monkeypatch.setattr(outputs, "OSASCRIPT", "/bin/sh")  # un file che esiste, al posto di osascript
    monkeypatch.setattr(outputs, "_windows_exe", lambda *parts: "/bin/sh")
    cmd, _ = outputs._picker_command(tricky)
    assert cmd[0] == "/bin/sh" and cmd[-1] == str(tricky)
    assert all(str(tricky) not in part for part in cmd[:-1])
    monkeypatch.setattr(outputs.sys, "platform", "win32")
    cmd, extra = outputs._picker_command(tricky)
    assert extra["env"]["BANANA_INITIAL"] == str(tricky) and all(str(tricky) not in p for p in cmd)
    monkeypatch.setattr(outputs.sys, "platform", "linux")
    monkeypatch.setattr(outputs.shutil, "which", lambda n: None)
    assert outputs._picker_command(tricky) is None


# --- pulsante "Dove salvo gli stem?": apertura della cartella corrente ------------------


def test_reveal_output_folder_creates_and_opens_it(tmp_path, _isolated_home, monkeypatch):
    from stem_splitter import outputs

    opened = []
    monkeypatch.setattr(outputs, "reveal", lambda p: opened.append(p))
    c = _app_client(tmp_path)
    r = c.post("/api/reveal-output")
    assert r.status_code == 200
    expected = _isolated_home / "Music" / "Banana Split"
    assert opened == [expected] and expected.is_dir()
    # senza l'header dell'app non si può chiedere di aprire cartelle
    from stem_splitter.server import create_app

    bare = _local_client(create_app(FakeSeparator("cpu"), tmp_path / "jobs2"))
    assert bare.post("/api/reveal-output").status_code == 403


def test_reveal_without_file_manager_is_a_clean_error(tmp_path, monkeypatch):
    from stem_splitter import outputs

    def no_opener(*a, **k):
        raise FileNotFoundError("xdg-open")

    monkeypatch.setattr(outputs.subprocess, "Popen", no_opener)
    with pytest.raises(RuntimeError, match="aprire la cartella"):
        outputs.reveal(tmp_path)
    assert _app_client(tmp_path).post("/api/reveal-output").status_code == 501


# --- sicurezza: niente codice eseguito da file manomessi -------------------------------


def _fake_model_setup(monkeypatch, tmp_path):
    from stem_splitter import weights

    good = b"modello buono"
    import hashlib
    monkeypatch.setattr(weights, "FILES", {"m": ["aaaa-bbbb.th"]})
    monkeypatch.setattr(weights, "SHA256", {"aaaa-bbbb.th": hashlib.sha256(good).hexdigest()})
    monkeypatch.setattr(weights, "cache_dir", lambda: tmp_path / "hub")
    return weights, good


def test_tampered_model_in_cache_is_replaced(monkeypatch, tmp_path):
    weights, good = _fake_model_setup(monkeypatch, tmp_path)
    (tmp_path / "hub").mkdir()
    (tmp_path / "hub" / "aaaa-bbbb.th").write_bytes(b"pickle con un trojan")
    downloads = []
    monkeypatch.setattr(weights, "_download", lambda url, dest: (downloads.append(url), dest.write_bytes(good)))
    [path] = weights.ensure_model_files("m")
    assert path.read_bytes() == good and len(downloads) == 1


def test_bad_download_is_rejected_and_never_cached(monkeypatch, tmp_path):
    weights, _ = _fake_model_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(weights, "_download", lambda url, dest: dest.write_bytes(b"file diverso"))
    with pytest.raises(weights.ModelIntegrityError, match="non corrisponde"):
        weights.ensure_model_files("m")
    assert not any((tmp_path / "hub").iterdir())  # né il file né il temporaneo


def test_good_cached_model_is_not_downloaded_again(monkeypatch, tmp_path):
    weights, good = _fake_model_setup(monkeypatch, tmp_path)
    (tmp_path / "hub").mkdir()
    (tmp_path / "hub" / "aaaa-bbbb.th").write_bytes(good)
    monkeypatch.setattr(weights, "_download", lambda *a: (_ for _ in ()).throw(AssertionError("download inutile")))
    assert weights.ensure_model_files("m")[0].read_bytes() == good


def test_pinned_hashes_cover_every_model_and_match_names():
    from stem_splitter import weights
    from stem_splitter.separator import QUALITIES, STEM_OPTIONS

    used = {q.plan(six)[0] for q in QUALITIES.values() for six in (False, True)}
    assert used <= set(weights.FILES)
    for files in weights.FILES.values():
        for f in files:
            assert weights.SHA256[f].startswith(f.split("-")[1].split(".")[0])  # prefisso ufficiale
            assert len(weights.SHA256[f]) == 64


def test_media_file_cannot_make_ffmpeg_use_the_network(tmp_path, monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    hits = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(404)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    port = srv.server_address[1]
    evil = tmp_path / "canzone.mp3"
    evil.write_text(f"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nhttp://127.0.0.1:{port}/spia.ts\n#EXT-X-ENDLIST\n")
    with pytest.raises(ValueError):
        load_audio(evil, SR)
    srv.shutdown()
    assert hits == []


@pytest.mark.parametrize("name", ["Evil.app", "Strumento.command", "Plugin.bundle"])
def test_app_bundles_are_never_output_folders_or_opened(tmp_path, monkeypatch, name):
    from stem_splitter import outputs

    pkg = tmp_path / name
    pkg.mkdir()
    r = _app_client(tmp_path).post("/api/settings", json={"output_dir": str(pkg)})
    assert r.status_code == 400 and "applicazione" in r.json()["detail"]
    launched = []
    monkeypatch.setattr(outputs.subprocess, "Popen", lambda *a, **k: launched.append(a))
    with pytest.raises(RuntimeError, match="non è una cartella normale"):
        outputs.reveal(pkg)
    # anche se qualcuno scrivesse a mano il percorso nelle impostazioni
    outputs.save_settings(output_dir=str(pkg))
    assert _app_client(tmp_path).post("/api/reveal-output").status_code in (400, 501)
    assert launched == []


# --- chiave d'accesso locale ------------------------------------------------------------


def _auth_app(tmp_path, token="segreto-di-prova"):
    from stem_splitter.server import create_app

    return create_app(FakeSeparator("cpu"), tmp_path / "jobs", on_shutdown=lambda: None, token=token)


def test_api_requires_the_launch_key(tmp_path):
    app = _auth_app(tmp_path)
    c = _local_client(app, headers={"X-Stem-Splitter": "1"})
    for method, path in [("get", "/api/info"), ("get", "/api/jobs"), ("get", "/api/settings"),
                         ("post", "/api/shutdown"), ("post", "/api/reveal-output"), ("post", "/api/launch-code")]:
        assert getattr(c, method)(path).status_code == 401, path
    assert c.get("/api/info", headers={"X-Banana-Token": "sbagliato"}).status_code == 401
    assert c.get("/api/info", headers={"X-Banana-Token": "segreto-di-prova"}).status_code == 200


def test_one_time_code_gives_cookie_once(tmp_path):
    app = _auth_app(tmp_path)
    c = _local_client(app)
    code = app.state.auth.new_code()
    r = c.get(f"/?c={code}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert c.get("/api/info").status_code == 200  # il client ora ha il cookie
    other = _local_client(app)
    assert other.get(f"/?c={code}", follow_redirects=False).status_code == 200  # codice già usato: niente cookie
    assert "set-cookie" not in other.get(f"/?c={code}", follow_redirects=False).headers
    assert other.get("/api/info").status_code == 401


def test_hello_proves_identity_without_revealing_key(tmp_path):
    from stem_splitter.auth import proof

    c = _local_client(_auth_app(tmp_path))
    r = c.get("/api/hello?nonce=n123").json()
    assert r["proof"] == proof("segreto-di-prova", "n123") and "segreto-di-prova" not in str(r)


def test_launcher_does_not_trust_an_impostor_server(tmp_path, monkeypatch):
    """Un programma qualsiasi sulla porta 8765 che si spaccia per Banana Split non viene creduto."""
    import json as _json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from stem_splitter import app as launcher
    from stem_splitter.auth import write_token_file

    seen_tokens = []

    class Impostor(BaseHTTPRequestHandler):
        def do_GET(self):
            seen_tokens.append(self.headers.get("X-Banana-Token"))
            body = _json.dumps({"app": "banana-split", "proof": "inventata"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Impostor)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    write_token_file(launcher._token_file(), "chiave-vera")
    assert launcher._probe(srv.server_address[1]) is None
    srv.shutdown()
    assert seen_tokens == [None]  # la chiave non è mai stata inviata all'impostore


def test_token_file_is_private(tmp_path):
    import stat

    from stem_splitter.auth import read_token_file, write_token_file

    f = tmp_path / "token"
    write_token_file(f, "abc")
    assert read_token_file(f) == "abc" and stat.S_IMODE(f.stat().st_mode) == 0o600


def test_folder_with_app_structure_is_refused(tmp_path):
    from stem_splitter import outputs

    fake_app = tmp_path / "Cartella innocua"
    (fake_app / "Contents" / "MacOS").mkdir(parents=True)
    with pytest.raises(ValueError, match="applicazione"):
        outputs.validate_output_dir(str(fake_app))
    with pytest.raises(RuntimeError, match="non è una cartella normale"):
        outputs.reveal(fake_app)
    link = tmp_path / "link-normale"
    link.symlink_to(fake_app)
    with pytest.raises(RuntimeError, match="non è una cartella normale"):
        outputs.reveal(link)


def test_unknown_upload_extensions_are_neutralised(song, tmp_path):
    from stem_splitter.jobs import JobManager

    m = JobManager(FakeSeparator("cpu"), tmp_path / "jobs")
    for name, expected in [("brano.mp3", ".mp3"), ("Video.MOV", ".mov"), ("lista.m3u8", ".audio"), ("x.sh", ".audio")]:
        src = tmp_path / f"up-{name}"
        src.write_bytes(song.read_bytes())
        job = m.submit(name, src, "vocals", "standard", "wav")
        assert job.input_path.suffix == expected, name
        m.delete(job.id)


def test_idle_shutdown_after_last_tab_closes(tmp_path, monkeypatch):
    """Senza ping (nessuna scheda aperta) l'app si chiude; con i ping resta accesa."""
    import stem_splitter.server as srv

    closed = []
    monkeypatch.setattr(srv, "_start_idle_watchdog",
                        lambda *a, **k: _orig_watchdog(*a, **{**k, "every": 0.05}))
    app = srv.create_app(FakeSeparator("cpu"), tmp_path / "jobs", on_shutdown=lambda: closed.append(1),
                         idle_timeout=0.6)
    c = _local_client(app, headers={"X-Stem-Splitter": "1"})
    for _ in range(6):  # una scheda aperta continua a mandare ping
        assert c.post("/api/ping").status_code == 200
        time.sleep(0.2)
    assert not closed
    time.sleep(1.2)  # nessun ping: si chiude
    assert closed == [1]


def test_idle_shutdown_waits_for_running_job(song, tmp_path, monkeypatch):
    import stem_splitter.server as srv

    closed = []
    monkeypatch.setattr(srv, "_start_idle_watchdog",
                        lambda *a, **k: _orig_watchdog(*a, **{**k, "every": 0.05}))
    app = srv.create_app(SlowSeparator("cpu"), tmp_path / "jobs", on_shutdown=lambda: closed.append(1),
                         idle_timeout=0.5)
    c = _local_client(app, headers={"X-Stem-Splitter": "1"})
    with open(song, "rb") as f:
        job_id = c.post("/api/jobs", files={"file": ("a.mp3", f)}, data={"stem": "vocals"}).json()["id"]
    time.sleep(1.5)  # il lavoro dura ~10 s: niente chiusura nel frattempo
    assert not closed and app.state.manager.get(job_id).status in ("queued", "running")
    c.delete(f"/api/jobs/{job_id}")


def test_model_files_numpy_references_resolve():
    """I .th di Demucs citano numpy.core.multiarray (numpy 1): deve risolversi anche con numpy 2."""
    import pickle

    for ref in (b"numpy.core.multiarray\nscalar", b"numpy.core.multiarray\n_reconstruct"):
        assert callable(pickle.loads(b"c" + ref + b"\n."))


def test_spec_bundles_numpy_core_shims():
    spec = (Path(__file__).parents[1] / "packaging" / "stem_splitter.spec").read_text()
    assert 'collect_submodules("numpy.core")' in spec


from stem_splitter.server import _start_idle_watchdog as _orig_watchdog  # noqa: E402


def test_save_audio_streams_in_chunks_bit_exact(tmp_path):
    """Il salvataggio a blocchi produce esattamente gli stessi campioni (anche oltre un blocco)."""
    from stem_splitter import audio

    x = (0.5 * np.random.default_rng(1).standard_normal((2, audio._CHUNK * 2 + 1234))).astype(np.float32)
    p = audio.save_audio(x, tmp_path / "x", 44100, "wav", bit_depth="32f")
    y = audio.load_audio(p, 44100)
    assert y.shape == x.shape and np.array_equal(y, x)


@pytest.mark.skipif(sys.platform == "win32", reason="script shell")
def test_save_audio_explains_silent_ffmpeg_exit(tmp_path, monkeypatch):
    """Se ffmpeg muore senza messaggi, l'errore spiega il motivo invece di restare vuoto."""
    from stem_splitter import audio

    fake = tmp_path / "ffmpeg"
    fake.write_text("#!/bin/sh\nkill -9 $$\n")
    fake.chmod(0o755)
    monkeypatch.setattr(audio, "ffmpeg_exe", lambda: str(fake))
    with pytest.raises(RuntimeError) as e:
        audio.save_audio(np.zeros((2, 44100 * 5), np.float32), tmp_path / "x", 44100, "wav")
    assert "SIGKILL" in str(e.value) and "memoria" in str(e.value)
    assert "0xC0000005" in audio._exit_reason(0xC0000005)  # su Windows il codice è senza segno


# --- Tonalità e velocità per sorgente ---------------------------------------


def sine(f, sec=3.0, ch=2):
    t = np.arange(int(SR * sec)) / SR
    return np.tile(0.3 * np.sin(2 * np.pi * f * t), (ch, 1)).astype(np.float32)


def peak_hz(x):
    s = np.abs(np.fft.rfft(x[0] * np.hanning(x.shape[1])))
    return np.argmax(s) * SR / x.shape[1]


class SineSeparator(FakeSeparator):
    """Ogni sorgente è la stessa sinusoide a 440 Hz."""

    def _run(self, model, mix, shifts, overlap, report):
        return torch.stack([torch.from_numpy(sine(440, mix.shape[1] / SR))] * len(model.sources))


def test_settings_suffix():
    from stem_splitter.outputs import settings_suffix

    assert settings_suffix(0, 1.0) == ""
    assert settings_suffix(2, 0.9) == " (+2 st, 90%)"
    assert settings_suffix(-3, 1.0) == " (\u22123 st)"
    assert settings_suffix(0, 1.2) == " (120%)"


def test_default_never_calls_engine(song, tmp_path, monkeypatch):
    monkeypatch.setattr("stem_splitter.stretch.stretch", lambda *a, **k: pytest.fail("chiamato"))
    out = FakeSeparator("cpu").separate(song, tmp_path, fmt="wav")
    assert {p.name for p in out.values()} == {"vocals.wav", "drums.wav", "instrumental.wav"}


def test_pitch_tempo_lengths_and_names(song, tmp_path):
    out = FakeSeparator("cpu").separate(song, tmp_path, fmt="wav", samplerate=96000,
                                        pitch=2, tempo=0.9, midside="mix")
    n = load_audio(song, SR).shape[1]
    assert out["vocals"].name == "vocals (+2 st, 90%).wav"
    assert out["mix_mid"].name == "mix_mid (+2 st, 90%).wav"
    for p in out.values():
        assert load_audio(p, 96000).shape[1] == round(round(n / 0.9) * 96000 / SR)


def test_drums_source_not_transposed(song, tmp_path):
    out = SineSeparator("cpu").separate(song, tmp_path, fmt="wav", bit_depth="32f", pitch=5,
                                        stem="all4")
    assert abs(peak_hz(load_audio(out["drums"], SR)) / 440 - 1) < 0.01
    assert abs(peak_hz(load_audio(out["vocals"], SR)) / (440 * 2 ** (5 / 12)) - 1) < 0.01


def test_cancel_between_sources(song, tmp_path):
    calls = []

    def progress(p, msg):
        if msg.startswith("Cambio tonalità"):
            calls.append(p)
            if len(calls) == 2:
                raise JobCancelled()

    with pytest.raises(JobCancelled):
        FakeSeparator("cpu").separate(song, tmp_path, fmt="wav", pitch=2, progress=progress)
    assert len(calls) == 2
    assert not [p for p in tmp_path.iterdir() if p.is_file()]


@pytest.mark.parametrize("kw", [{"pitch": 13}, {"pitch": -13}, {"tempo": 0.4}, {"tempo": 1.6}])
def test_pitch_tempo_out_of_range(song, tmp_path, kw):
    class Boom(FakeSeparator):
        def load_model(self, name):
            raise AssertionError("modello caricato prima della validazione")

    with pytest.raises(ValueError):
        Boom("cpu").separate(song, tmp_path, **kw)


# --- Tonalità e velocità: caricamento unico, preascolto, lavori, CLI ---------------------


def _upload(client, song, name="My Song.mp3"):
    with open(song, "rb") as f:
        return client.post("/api/uploads", files={"file": (name, f, "audio/mpeg")})


def _wav_info(content: bytes):
    import io
    import wave

    with wave.open(io.BytesIO(content)) as w:
        return w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()


def done_files(work, job_id):
    return sorted((work / job_id / "stems").glob("*.wav"))


def test_upload_preview_and_job_with_pitch_tempo(song, tmp_path):
    work = tmp_path / "jobs"
    from stem_splitter.server import create_app

    client = _local_client(create_app(FakeSeparator("cpu"), work), headers={"X-Stem-Splitter": "1"})
    r = _upload(client, song)
    assert r.status_code == 200, r.text
    up = r.json()
    assert re.fullmatch(r"up-[0-9a-f]{12}", up["id"]) and up["filename"] == "My Song.mp3"
    assert abs(up["duration"] - 6.0) < 0.2
    pv = client.get(f"/api/uploads/{up['id']}/preview")
    assert pv.status_code == 200
    ch, width, rate, frames = _wav_info(pv.content)
    assert (ch, width, rate) == (2, 2, 44100) and abs(frames / rate - up["duration"]) < 0.01

    r = client.post("/api/jobs", data={"upload_id": up["id"], "stem": "vocals", "pitch": "2", "tempo": "0.9", "save_to_folder": "true"})
    assert r.status_code == 200, r.text
    job = r.json()
    assert job["pitch"] == 2 and job["tempo"] == 0.9
    done = _wait(client, job["id"]).json()
    assert done["status"] == "done", done
    assert [s["name"] for s in done["stems"]] == ["vocals", "instrumental"]
    assert [p.name for p in done_files(work, job["id"])] == ["instrumental (+2 st, 90%).wav", "vocals (+2 st, 90%).wav"]
    # nomi di download e zip seguono lo stesso suffisso
    assert "My%20Song%20-%20vocals%20%28%2B2%20st%2C%2090%25%29.wav" in \
        client.get(done["stems"][0]["url"]).headers["content-disposition"]
    cd = client.get(f"/api/jobs/{job['id']}/zip").headers["content-disposition"]
    assert "%28%2B2%20st%2C%2090%25%29" in cd and "stems.zip" in cd
    # cartella di destinazione col suffisso
    assert done["export_dir"] and "(+2 st, 90%)" in Path(done["export_dir"]).name
    # l'upload è consumato: secondo uso 404, nessuna cartella orfana
    r = client.post("/api/jobs", data={"upload_id": up["id"]})
    assert r.status_code == 404
    assert client.get(f"/api/uploads/{up['id']}/preview").status_code == 404
    assert [p.name for p in work.iterdir() if p.name.startswith("up-")] == []


def test_default_settings_keep_default_names(song, tmp_path):
    client = _app_client(tmp_path)
    up = _upload(client, song).json()
    job = client.post("/api/jobs", data={"upload_id": up["id"], "stem": "vocals", "save_to_folder": "true"}).json()
    done = _wait(client, job["id"]).json()
    assert [s["name"] for s in done["stems"]] == ["vocals", "instrumental"]
    assert done["pitch"] == 0 and done["tempo"] == 1.0
    assert "stems.zip" in client.get(f"/api/jobs/{job['id']}/zip").headers["content-disposition"]
    assert Path(done["export_dir"]).name.endswith(" - Banana Split") and "%" not in Path(done["export_dir"]).name


def test_upload_errors(song, tmp_path):
    client = _app_client(tmp_path)
    unknown = "up-" + "0" * 12
    assert client.post("/api/jobs", data={"upload_id": unknown}).status_code == 404
    assert client.get(f"/api/uploads/{unknown}/preview").status_code == 404
    assert client.delete(f"/api/uploads/{unknown}").status_code == 404
    for bad in ("..", "up-../..", "up-ABCDEF012345", "up-123", "../etc"):
        assert client.get(f"/api/uploads/{bad}/preview").status_code == 404
        assert client.post("/api/jobs", data={"upload_id": bad}).status_code == 404
    up = _upload(client, song).json()
    # file e upload_id insieme, o nessuno dei due
    with open(song, "rb") as f:
        r = client.post("/api/jobs", files={"file": ("a.mp3", f)}, data={"upload_id": up["id"]})
    assert r.status_code == 400
    assert client.post("/api/jobs", data={"stem": "vocals"}).status_code == 400
    # parametri non validi non consumano l'upload
    for data in ({"pitch": "13"}, {"pitch": "-13"}, {"tempo": "2"}, {"tempo": "0.4"}, {"tempo": "nan"}):
        assert client.post("/api/jobs", data={"upload_id": up["id"], **data}).status_code == 400, data
    with open(song, "rb") as f:
        assert client.post("/api/jobs", files={"file": ("a.mp3", f)}, data={"pitch": "13"}).status_code == 400
    assert client.get(f"/api/uploads/{up['id']}/preview").status_code == 200
    assert client.delete(f"/api/uploads/{up['id']}").status_code == 200
    assert client.get(f"/api/uploads/{up['id']}/preview").status_code == 404
    assert not any(p.name.startswith("up-") for p in (tmp_path / "jobs").iterdir())
    # file non audio rifiutato e ripulito
    r = client.post("/api/uploads", files={"file": ("x.mp3", b"not audio")})
    assert r.status_code == 400
    assert not any(p.name.startswith("up-") for p in (tmp_path / "jobs").iterdir())


def test_upload_routes_need_key_and_header(song, tmp_path):
    key = {"X-Banana-Token": "segreto-di-prova"}
    c = _local_client(_auth_app(tmp_path), headers={"X-Stem-Splitter": "1"})
    for method, path in [("post", "/api/uploads"), ("get", "/api/uploads/up-000000000000/preview"),
                         ("get", "/api/uploads/up-000000000000/render?seconds=1"),
                         ("delete", "/api/uploads/up-000000000000")]:
        assert getattr(c, method)(path).status_code == 401, path
    with open(song, "rb") as f:
        up = c.post("/api/uploads", files={"file": ("a.mp3", f)}, headers=key).json()
    assert c.get(f"/api/uploads/{up['id']}/preview", headers=key).status_code == 200
    nh = _local_client(c.app, headers=key)  # chiave ma senza header personalizzato
    assert nh.post("/api/uploads", files={"file": ("a.mp3", b"x")}).status_code == 403
    assert nh.delete(f"/api/uploads/{up['id']}").status_code == 403
    assert nh.post("/api/jobs", data={"upload_id": up["id"]}).status_code == 403


def test_render_returns_processed_slice(song, tmp_path):
    client = _app_client(tmp_path)
    up = _upload(client, song).json()
    url = f"/api/uploads/{up['id']}/render"
    r = client.get(url, params={"pitch": 2, "tempo": 0.9, "start": 1.0, "seconds": 2.0})
    assert r.status_code == 200 and r.headers["content-type"].startswith("audio/wav")
    ch, width, rate, frames = _wav_info(r.content)
    assert (ch, width, rate) == (2, 2, 44100) and frames == round(2.0 * 44100 / 0.9)
    # tratto che esce dalla fine del brano: si taglia a fine brano
    total = round(up["duration"] * 44100)
    r = client.get(url, params={"pitch": 0, "tempo": 1.25, "start": 5.5, "seconds": 3})
    n = min(round(3 * 44100), _wav_info(client.get(f"/api/uploads/{up['id']}/preview").content)[3] - round(5.5 * 44100))
    assert _wav_info(r.content)[3] == round(n / 1.25) and 0 < n < 3 * 44100
    # identità: il tratto in chiaro
    r = client.get(url, params={"start": 0, "seconds": 1})
    assert _wav_info(r.content)[3] == 44100
    for params in ({"seconds": 31}, {"seconds": 0}, {"seconds": -1}, {"seconds": 1, "start": -1},
                   {"seconds": 1, "pitch": 13}, {"seconds": 1, "tempo": 2}, {"seconds": 1, "start": 99},
                   {"seconds": 1, "start": "inf"}, {"seconds": "inf"}, {"seconds": "nan"}, {"seconds": 1, "start": "nan"}):
        assert client.get(url, params=params).status_code == 400, params
    assert client.get("/api/uploads/up-000000000000/render", params={"seconds": 1}).status_code == 404


def test_expired_uploads_are_purged(song, tmp_path):
    from stem_splitter.jobs import JobManager

    work = tmp_path / "jobs"
    client = _app_client(tmp_path)
    up = _upload(client, song).json()
    mgr = client.app.state.manager
    past = time.time() - 3 * 24 * 3600
    os.utime(work / up["id"], (past, past))
    mgr.purge_expired()
    assert not (work / up["id"]).exists()
    assert client.get(f"/api/uploads/{up['id']}/preview").status_code == 404
    # anche dopo un riavvio
    (work / "up-0123456789ab").mkdir()
    (work / "up-0123456789ab" / "input.mp3").write_bytes(b"x")
    os.utime(work / "up-0123456789ab", (past, past))
    JobManager(FakeSeparator("cpu"), work, ttl_hours=24)
    assert not (work / "up-0123456789ab").exists()


def test_delete_cancels_running_job_with_pitch_tempo(song, tmp_path):
    work = tmp_path / "jobs"
    from stem_splitter.server import create_app

    client = _local_client(create_app(SlowSeparator("cpu"), work), headers={"X-Stem-Splitter": "1"})
    up = _upload(client, song).json()
    job_id = client.post("/api/jobs", data={"upload_id": up["id"], "pitch": "3", "tempo": "1.2"}).json()["id"]
    _wait(client, job_id, statuses=("running",))
    time.sleep(0.3)
    assert client.delete(f"/api/jobs/{job_id}").status_code == 200
    for _ in range(50):
        if not (work / job_id).exists():
            break
        time.sleep(0.1)
    assert not (work / job_id).exists()


def test_cli_passes_pitch_and_tempo(song, tmp_path, monkeypatch, capsys):
    from stem_splitter import cli

    seen = {}

    class Rec:
        def __init__(self, device=None):
            self.info = type("I", (), {"label": "cpu"})()

        def separate(self, path, out, **kw):
            seen.update(kw)
            return {}

    monkeypatch.setattr("stem_splitter.separator.Separator", Rec)
    cli.main(["split", str(song), "--pitch", "2", "--tempo", "0.9", "-o", str(tmp_path / "o")])
    assert seen["pitch"] == 2 and seen["tempo"] == 0.9
    seen.clear()
    cli.main(["split", str(song), "-o", str(tmp_path / "o")])
    assert seen["pitch"] == 0 and seen["tempo"] == 1.0
    for bad in (["--pitch", "13"], ["--tempo", "2"], ["--pitch", "1.5"], ["--tempo", "x"]):
        seen.clear()
        with pytest.raises(SystemExit) as exc:
            cli.main(["split", str(song), *bad])
        assert exc.value.code == 2 and not seen


def test_preview_and_render_of_vanished_upload_are_404(song, tmp_path):
    import shutil

    client = _app_client(tmp_path)
    up = _upload(client, song).json()
    shutil.rmtree(tmp_path / "jobs" / up["id"])  # sparito mentre il record esiste ancora
    assert client.get(f"/api/uploads/{up['id']}/preview").status_code == 404
    assert client.get(f"/api/uploads/{up['id']}/render", params={"seconds": 1}).status_code == 404
