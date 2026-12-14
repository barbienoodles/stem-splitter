"""API web + interfaccia grafica (FastAPI)."""

from __future__ import annotations

import math
import os
import tempfile
import threading
import time
import uuid
import wave
import zipfile
from pathlib import Path

import numpy as np
from fastapi import Body, Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from . import __version__
from . import outputs as out
from . import stretch as _stretch
from .audio import BIT_DEPTHS, FORMATS, INPUT_EXTENSIONS, MP3_MAX_RATE, SAMPLE_RATES, validate_output
from .auth import AuthMiddleware, LocalAuth, proof
from .jobs import PREVIEW_RATE, JobManager
from .outputs import safe_name, settings_suffix
from .separator import (DEFAULT_STEM, MIDSIDE_MODES, PITCH_RANGE, QUALITIES, STEM_OPTIONS, TEMPO_RANGE,
                        Separator)

STATIC_DIR = Path(__file__).parent / "static"
MAX_UPLOAD_MB = int(os.environ.get("STEM_SPLITTER_MAX_MB", "200"))
MAX_RENDER_SECONDS = 30
MEDIA_TYPES = {"wav": "audio/wav", "flac": "audio/flac", "mp3": "audio/mpeg"}


def default_workdir() -> Path:
    return out.app_home() / "jobs"


APP_ID = "banana-split"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def _host_name(header: str) -> str:
    """Nome dell'host senza porta: 'localhost:8765' → 'localhost', '[::1]:8765' → '::1'."""
    header = header.strip().lower()
    if header.startswith("["):
        return header[1:header.find("]")] if "]" in header else header
    return header.rsplit(":", 1)[0] if header.count(":") == 1 else header


class HostCheckMiddleware:
    """Rifiuta le richieste con un Host diverso da quelli attesi.

    Protegge dal DNS rebinding: un sito malevolo può far risolvere il proprio dominio a
    127.0.0.1 e diventare "stessa origine" della nostra pagina, aggirando il controllo
    dell'header personalizzato. Il browser però continua a inviare il suo Host (evil.example).
    """

    def __init__(self, app, allowed_hosts):
        self.app = app
        self.allowed = {h.lower().strip("[]") for h in allowed_hosts}

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and "*" not in self.allowed:
            host = dict(scope.get("headers") or []).get(b"host", b"").decode("latin-1")
            if _host_name(host) not in self.allowed:
                await PlainTextResponse("Host non consentito", status_code=400)(scope, receive, send)
                return
        await self.app(scope, receive, send)




def require_app_header(x_stem_splitter: str | None = Header(None)) -> None:
    """Le richieste che modificano qualcosa devono avere un header personalizzato.

    Un header non standard costringe il browser a chiedere il permesso CORS, che non diamo:
    così un altro sito aperto nel browser non può caricare file o chiudere l'app su localhost.
    """
    if x_stem_splitter != "1":
        raise HTTPException(403, "Richiesta non consentita")


def _start_idle_watchdog(app, manager, on_shutdown, idle_timeout: float, every: float = 5.0) -> None:
    def watch() -> None:
        while True:
            time.sleep(min(every, idle_timeout))
            if manager.busy():
                app.state.last_seen = time.monotonic()
            elif time.monotonic() - app.state.last_seen > idle_timeout:
                print("Nessuna scheda aperta: Banana Split si chiude.")
                on_shutdown()
                return

    threading.Thread(target=watch, daemon=True, name="idle-watchdog").start()


def create_app(
    separator: Separator | None = None,
    workdir: Path | None = None,
    on_shutdown=None,
    allowed_hosts=LOCAL_HOSTS,
    token: str | None = None,
    idle_timeout: float | None = None,
) -> FastAPI:
    separator = separator or Separator()
    manager = JobManager(separator, workdir or default_workdir())
    app = FastAPI(title="Stem Splitter", version=__version__)
    app.state.manager = manager
    # chiave d'accesso per avvio (vedi auth.py); senza token l'app resta aperta, come nei test
    app.state.auth = LocalAuth(token) if token else None
    # la pagina aperta manda un "ping" ogni 20 s: se per idle_timeout secondi non arriva nulla
    # (scheda chiusa) e non ci sono lavori in corso, l'app si chiude da sola
    app.state.last_seen = time.monotonic()
    if on_shutdown is not None and idle_timeout:
        _start_idle_watchdog(app, manager, on_shutdown, idle_timeout)
    if app.state.auth:
        app.add_middleware(AuthMiddleware, auth=app.state.auth)
    # aggiunto per ultimo = eseguito per primo: l'Host si controlla prima di tutto
    app.add_middleware(HostCheckMiddleware, allowed_hosts=allowed_hosts)

    @app.get("/api/hello")
    def hello(nonce: str = ""):
        """Senza chiave: dice solo chi è, e lo dimostra (HMAC) a chi conosce già la chiave."""
        auth = app.state.auth
        return {"app": APP_ID, "proof": proof(auth.token, nonce) if (auth and nonce) else None}

    @app.post("/api/launch-code", dependencies=[Depends(require_app_header)])
    def launch_code():
        """Nuovo codice monouso per aprire la pagina (lo chiede un secondo avvio dell'app)."""
        if not app.state.auth:
            raise HTTPException(404, "Non disponibile")
        app.state.last_seen = time.monotonic()  # una scheda sta per aprirsi
        return {"code": app.state.auth.new_code()}

    @app.get("/api/info")
    def info():
        return {
            "app": APP_ID,
            "name": out.APP_NAME,
            "can_shutdown": on_shutdown is not None,
            "version": __version__,
            "device": separator.info.device,
            "device_label": separator.info.label,
            "platform": f"{separator.info.system} {separator.info.machine}",
            "stems": [{"key": o.key, "label": o.label, "outputs": o.names,
                       "six_stems": o.six_stems} for o in STEM_OPTIONS.values()],
            "default_stem": DEFAULT_STEM,
            "qualities": {k: q.label for k, q in QUALITIES.items()},
            "quality_details": {k: {
                "4": {"model": q.plan(False)[0], "shifts": q.plan(False)[1], "cost": q.cost(False)},
                "6": {"model": q.plan(True)[0], "shifts": q.plan(True)[1], "cost": q.cost(True)},
                "overlap": q.overlap} for k, q in QUALITIES.items()},
            "formats": list(FORMATS),
            "samplerates": list(SAMPLE_RATES),
            "bit_depths": list(BIT_DEPTHS),
            "mp3_max_rate": MP3_MAX_RATE,
            "midside": MIDSIDE_MODES,
            "input_extensions": list(INPUT_EXTENSIONS),
            "max_upload_mb": MAX_UPLOAD_MB,
        }

    @app.post("/api/ping", dependencies=[Depends(require_app_header)])
    def ping():
        app.state.last_seen = time.monotonic()
        return {"ok": True}

    @app.post("/api/shutdown", dependencies=[Depends(require_app_header)])
    def shutdown():
        if on_shutdown is None:
            raise HTTPException(404, "Non disponibile")
        on_shutdown()
        return {"ok": True}

    def _check_settings(pitch: int, tempo: float) -> None:
        if not PITCH_RANGE[0] <= pitch <= PITCH_RANGE[1]:
            raise HTTPException(400, f"Tonalità non valida: {pitch} (interi da {PITCH_RANGE[0]} a +{PITCH_RANGE[1]})")
        if not TEMPO_RANGE[0] <= tempo <= TEMPO_RANGE[1]:
            raise HTTPException(400, f"Velocità non valida: {tempo} (da {TEMPO_RANGE[0]} a {TEMPO_RANGE[1]})")

    # ---------- caricamento unico e preascolto ----------

    @app.post("/api/uploads", dependencies=[Depends(require_app_header)])
    async def create_upload(file: UploadFile = File(...)):
        tmp_path = await run_in_threadpool(_store_upload, file.file, manager.workdir)
        try:
            up = await run_in_threadpool(manager.store_upload, file.filename or "audio", tmp_path)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        finally:
            tmp_path.unlink(missing_ok=True)  # già spostato se è andato a buon fine
        return {"id": up.id, "filename": up.filename, "duration": round(up.duration, 3)}

    def _upload(up_id: str):
        up = manager.get_upload(up_id)
        if up is None or not up.preview.exists():
            raise HTTPException(404, "Caricamento non trovato o scaduto")
        return up

    @app.get("/api/uploads/{up_id}/preview")
    def upload_preview(up_id: str):
        path = _upload(up_id).preview
        try:
            path.stat()
        except OSError:  # rimosso (eliminato, consumato o scaduto) proprio ora
            raise HTTPException(404, "Caricamento non trovato o scaduto")
        return FileResponse(path, media_type="audio/wav")

    @app.get("/api/uploads/{up_id}/render")
    def upload_render(up_id: str, pitch: int = 0, tempo: float = 1.0, start: float = 0.0,
                      seconds: float = 10.0):
        """Tratto elaborato con il profilo "mix": ripiego per i browser senza AudioWorklet."""
        up = _upload(up_id)
        _check_settings(pitch, tempo)
        if not (math.isfinite(start) and math.isfinite(seconds)):
            raise HTTPException(400, "Inizio e durata devono essere numeri finiti")
        if not 0 < seconds <= MAX_RENDER_SECONDS:
            raise HTTPException(400, f"La durata deve essere tra 0 e {MAX_RENDER_SECONDS} secondi")
        if not start >= 0:
            raise HTTPException(400, "L'inizio non può essere negativo")
        tempo = round(tempo, 2)
        first = round(start * PREVIEW_RATE)
        try:
            with wave.open(str(up.preview)) as w:
                total = w.getnframes()
                if first >= total:
                    raise HTTPException(400, "L'inizio è oltre la fine del brano")
                w.setpos(first)
                raw = w.readframes(min(round(seconds * PREVIEW_RATE), total - first))
        except (wave.Error, FileNotFoundError):
            raise HTTPException(404, "Caricamento non trovato o scaduto")
        audio = (np.frombuffer(raw, dtype="<i2").reshape(-1, 2).T.astype(np.float32)) / 32768.0
        audio = _stretch.stretch(audio, PREVIEW_RATE, pitch, tempo, "mix")
        pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).round().astype("<i2")
        path = None
        try:
            fd, name = tempfile.mkstemp(dir=up.dir, suffix=".wav")
            os.close(fd)
            path = Path(name)
            with wave.open(str(path), "wb") as w:
                w.setnchannels(2)
                w.setsampwidth(2)
                w.setframerate(PREVIEW_RATE)
                w.writeframes(np.ascontiguousarray(pcm.T).tobytes())
        except FileNotFoundError:  # la cartella è sparita durante la richiesta
            raise HTTPException(404, "Caricamento non trovato o scaduto")
        except BaseException:
            if path is not None:
                path.unlink(missing_ok=True)
            raise
        return FileResponse(path, media_type="audio/wav", background=BackgroundTask(path.unlink, missing_ok=True))

    @app.delete("/api/uploads/{up_id}", dependencies=[Depends(require_app_header)])
    def delete_upload(up_id: str):
        up = manager.take_upload(up_id)
        if up is None:
            raise HTTPException(404, "Caricamento non trovato o scaduto")
        manager.discard_upload(up)
        return {"ok": True}

    @app.post("/api/jobs", dependencies=[Depends(require_app_header)])
    async def create_job(
        file: UploadFile | None = File(None),
        upload_id: str | None = Form(None),
        stem: str = Form(DEFAULT_STEM),
        quality: str = Form("standard"),
        format: str = Form("wav"),
        samplerate: int = Form(44100),
        bit_depth: str = Form("24"),
        midside: str = Form("off"),
        save_to_folder: bool = Form(False),
        pitch: int = Form(0),
        tempo: float = Form(1.0),
    ):
        if (file is None) == (upload_id is None):
            raise HTTPException(400, "Indica un solo brano: un file oppure un upload_id")
        if stem not in STEM_OPTIONS:
            raise HTTPException(400, f"Stem non valido: {stem}")
        if quality not in QUALITIES:
            raise HTTPException(400, f"Qualità non valida: {quality}")
        if midside not in MIDSIDE_MODES:
            raise HTTPException(400, f"Modalità Mid/Side non valida: {midside}")
        _check_settings(pitch, tempo)
        try:
            validate_output(format, samplerate, bit_depth)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        tempo = round(tempo, 2)
        dest = out.output_dir() if save_to_folder else None

        if upload_id is not None:
            up = manager.take_upload(upload_id)  # atomico: un secondo uso non lo trova più
            if up is None:
                raise HTTPException(404, "Caricamento non trovato o scaduto")
            try:
                job = manager.submit(up.filename, up.path, stem, quality, format, samplerate,
                                     bit_depth, midside, dest_dir=dest, pitch=pitch, tempo=tempo)
            finally:
                manager.discard_upload(up)  # il file è già passato al lavoro: resta solo la cartella
            return job.to_dict()

        # copia su disco fuori dall'event loop; il file temporaneo non sopravvive a nessun errore
        tmp_path = await run_in_threadpool(_store_upload, file.file, manager.workdir)
        try:
            job = manager.submit(file.filename or "audio", tmp_path, stem, quality, format,
                                 samplerate, bit_depth, midside, dest_dir=dest,
                                 pitch=pitch, tempo=tempo)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return job.to_dict()

    def _job(job_id: str):
        job = manager.get(job_id)
        if job is None:
            raise HTTPException(404, "Lavoro non trovato")
        return job

    # ---------- cartella di destinazione ----------

    def _settings() -> dict:
        saved = out.load_settings()
        return {
            "output_dir": str(out.output_dir()),
            "output_dir_short": out.display_path(out.output_dir()),
            "save_to_folder": bool(saved.get("save_to_folder", True)),
            "can_pick_folder": out.can_pick_folder(),
        }

    @app.get("/api/settings")
    def get_settings():
        return _settings()

    @app.post("/api/settings", dependencies=[Depends(require_app_header)])
    def set_settings(body: dict = Body(...)):
        changes = {}
        if "output_dir" in body:
            try:
                changes["output_dir"] = str(out.validate_output_dir(str(body["output_dir"])))
            except ValueError as exc:
                raise HTTPException(400, str(exc))
        if "save_to_folder" in body:
            changes["save_to_folder"] = bool(body["save_to_folder"])
        out.save_settings(**changes)
        return _settings()

    @app.post("/api/pick-folder", dependencies=[Depends(require_app_header)])
    async def pick_folder():
        try:
            chosen = await run_in_threadpool(out.pick_folder, out.output_dir())
        except out.PickerUnavailable as exc:
            raise HTTPException(501, str(exc))
        if chosen is None:
            return {**_settings(), "cancelled": True}
        try:
            out.save_settings(output_dir=str(out.validate_output_dir(str(chosen))))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return _settings()

    @app.post("/api/jobs/{job_id}/reveal", dependencies=[Depends(require_app_header)])
    def reveal_job(job_id: str):
        job = _job(job_id)
        if not job.export_dir or not job.export_dir.is_dir():
            raise HTTPException(404, "Gli stem di questo lavoro non sono in una cartella")
        try:
            out.reveal(job.export_dir)
        except RuntimeError as exc:
            raise HTTPException(501, str(exc))
        return {"ok": True}

    @app.post("/api/reveal-output", dependencies=[Depends(require_app_header)])
    def reveal_output():
        """Apre nel Finder / Esplora file la cartella di destinazione corrente (la crea se manca)."""
        try:
            folder = out.validate_output_dir(str(out.output_dir()))
            out.reveal(folder)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except RuntimeError as exc:
            raise HTTPException(501, str(exc))
        return {"ok": True, "output_dir": str(folder)}

    @app.get("/api/jobs")
    def list_jobs():
        return [j.to_dict() for j in sorted(list(manager.jobs.values()), key=lambda j: -j.created)]

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str):
        return _job(job_id).to_dict()

    @app.delete("/api/jobs/{job_id}", dependencies=[Depends(require_app_header)])
    def delete_job(job_id: str):
        if not manager.delete(job_id):
            raise HTTPException(404, "Lavoro non trovato")
        return {"ok": True}

    def _base_name(job) -> str:
        return safe_name(Path(job.filename.replace("\\", "/")).stem)

    def _pack_name(job) -> str:
        """Nome dello zip: segue la cartella salvata, quindi include tonalità/velocità."""
        return safe_name(_base_name(job) + settings_suffix(job.pitch, job.tempo))

    @app.get("/api/jobs/{job_id}/stems/{name}")
    def get_stem(job_id: str, name: str):
        job = _job(job_id)
        path = job.outputs.get(name)
        if path is None or not path.exists():
            raise HTTPException(404, "Stem non trovato")
        return FileResponse(path, media_type=MEDIA_TYPES[job.fmt],
                            filename=f"{_base_name(job)} - {name}{settings_suffix(job.pitch, job.tempo)}.{job.fmt}")

    @app.get("/api/jobs/{job_id}/zip")
    def get_zip(job_id: str):
        job = _job(job_id)
        if job.status != "done":
            raise HTTPException(409, "Il lavoro non è ancora completato")
        # scritto una volta su disco nella cartella del lavoro e poi servito in streaming
        zip_path = manager.workdir / job.id / "stems.zip"
        if not zip_path.exists():
            part = zip_path.with_suffix(f".{uuid.uuid4().hex}.part")
            try:
                with zipfile.ZipFile(part, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
                    for name, path in job.outputs.items():
                        zf.write(path, f"{_base_name(job)} - {name}{settings_suffix(job.pitch, job.tempo)}.{job.fmt}")
                part.replace(zip_path)  # atomico: richieste concorrenti non vedono zip a metà
            finally:
                part.unlink(missing_ok=True)
        return FileResponse(zip_path, media_type="application/zip",
                            filename=f"{_pack_name(job)} - stems.zip")

    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
    return app



def _store_upload(src, directory: Path) -> Path:
    """Copia l'upload in un file temporaneo con limite di dimensione; lo rimuove in caso di errore."""
    limit = MAX_UPLOAD_MB * 1024 * 1024
    fd, name = tempfile.mkstemp(dir=directory, suffix=".upload")
    path = Path(name)
    size = 0
    try:
        with os.fdopen(fd, "wb") as out:
            while chunk := src.read(1024 * 1024):
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, f"File troppo grande (max {MAX_UPLOAD_MB} MB)")
                out.write(chunk)
        if size == 0:
            raise HTTPException(400, "File vuoto")
        return path
    except BaseException:
        path.unlink(missing_ok=True)
        raise
