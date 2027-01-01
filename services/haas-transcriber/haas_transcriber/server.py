"""OpenAI-compatible transcription endpoint backed by Haas-ja (GGUF) + Nemotron diarization.

Runs on the macOS host (Metal); Docker Desktop containers reach it at
http://docker.for.mac.localhost:<port>. It answers the same multipart request
meeting-api sends to the deferred transcription worker
(final_transcription._transcribe_via_service) and returns stt.v1-shaped JSON
like the Gemini adapter: text, language, duration and segments with
start/end/text/speaker. Speaker ids are anonymous per call (``h:<salt>:sN``)
and stay the same voice for the whole recording.

With ``HAAS_UPSTREAM_URL`` set, a request for a ``gemini-*`` model is bridged
(see bridge.py): the recording is diarized here, sent to that URL (the
production Gemini worker) with every pause over 2 s shortened, and the
worker's segments come back on the recording's timeline with meeting-wide
speaker ids. The caller's Authorization header is passed on unchanged, so this
service holds no provider credential. If diarization fails or finds no speech,
the original audio is passed on as it is (today's behaviour).

POST /v1/audio/diarize returns the diarizer's speaker turns only, so a caller
can keep another provider's text and relabel its speakers.

A request for a live model (``HAAS_LIVE_MODELS``, by default ``whisper-1`` as the Bot
sends, and ``haas-live``) is the Bot's realtime path (see realtime.py): a short clip is
split at pauses, each phrase is decoded by a resident haas-clipd, and the answer has the
Whisper worker's shape. It never waits for a recording in progress.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import shutil
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import io

import httpx
import numpy as np
import soundfile as sf
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

from . import bridge
from . import diarizer as diarizer_mod
from . import realtime
from .pipeline import (
    MIN_TURN_SECONDS,
    SAMPLE_RATE,
    HaasError,
    HaasGguf,
    decode_audio,
    merge_turns,
    transcribe_file,
    vocabulary_from_prompt,
)

logger = logging.getLogger("haas_transcriber")
if not logger.handlers:
    # uvicorn configures only its own loggers; without this, INFO lines (bridge ok ...) are lost.
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger.addHandler(_handler)
    logger.setLevel(os.getenv("HAAS_LOG_LEVEL", "INFO"))

BINARY = os.getenv("HAAS_GGUF_BIN", "")
MODEL = os.getenv("HAAS_GGUF_MODEL", "")
MODE = os.getenv("HAAS_MODE", "").strip() or None  # verbatim (model default) | intended
THREADS = int(os.getenv("HAAS_THREADS", "0") or 0) or None
DIARIZER_DEVICE = os.getenv("HAAS_DIARIZER_DEVICE", "cpu")
API_TOKEN = os.getenv("HAAS_API_TOKEN", "").strip()
MAX_UPLOAD_BYTES = int(os.getenv("HAAS_MAX_UPLOAD_BYTES", str(1024 * 1024 * 1024)))
MODEL_PREFIX = "haas-"
BRIDGED_PREFIX = "gemini-"
UPSTREAM_URL = os.getenv("HAAS_UPSTREAM_URL", "").strip()
# meeting-api waits DEFERRED_TRANSCRIPTION_TIMEOUT_SECONDS (1680 s) for the whole
# request; diarization of an hour takes about 80 s on an M3 Pro.
UPSTREAM_TIMEOUT = float(os.getenv("HAAS_UPSTREAM_TIMEOUT", "1560"))
_FORWARDED_HEADERS = ("authorization", "x-api-key", "x-transcription-tier")
LIVE_MODELS = {m.strip().lower() for m in os.getenv("HAAS_LIVE_MODELS", "whisper-1,haas-live").split(",")
               if m.strip()}
# The Bot's own credential (its TRANSCRIPTION_SERVICE_TOKEN) may be accepted for the live
# path only, besides HAAS_API_TOKEN.
LIVE_TOKEN = os.getenv("HAAS_LIVE_TOKEN", "").strip()
LIVE_ENABLED = bool(os.getenv("HAAS_CLIPD_BIN", "").strip())
_live_decoder: Optional[realtime.ClipDecoder] = None
_live_stats = {"requests": 0, "audio_seconds": 0.0, "elapsed": 0.0, "errors": 0, "since": time.monotonic()}
LIVE_STATS_EVERY = float(os.getenv("HAAS_LIVE_STATS_SECONDS", "60"))

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    if LIVE_ENABLED and os.getenv("HAAS_LIVE_PRELOAD", "1") != "0":
        try:
            await asyncio.to_thread(_live().start)
        except realtime.DecoderError as exc:
            logger.error("live decoder did not start: %s", exc)
    if os.getenv("HAAS_WARMUP", "1") != "0":
        await asyncio.to_thread(diarizer_mod.shared(device=DIARIZER_DEVICE).warm_up)
    yield
    if _live_decoder is not None:
        _live_decoder.close()


app = FastAPI(title="Haas-ja transcription", docs_url=None, redoc_url=None, openapi_url=None,
              lifespan=_lifespan)
# One recording at a time: the diarizer and haas-gguf each use every core.
_busy = asyncio.Semaphore(1)


def _check_token(request: Request) -> None:
    _require_token(request, [API_TOKEN])


def _require_token(request: Request, tokens: list) -> None:
    accepted = [t for t in tokens if t]
    if not accepted:
        return
    supplied = request.headers.get("X-API-Key", "")
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        supplied = auth[7:].strip()
    if not supplied or not any(hmac.compare_digest(supplied, t) for t in accepted):
        raise HTTPException(status_code=401, detail="Invalid or missing API token")


def _live() -> realtime.ClipDecoder:
    global _live_decoder
    if _live_decoder is None:
        _live_decoder = realtime.ClipDecoder(realtime.command_from_env())
    return _live_decoder


def _asr() -> HaasGguf:
    if not BINARY or not MODEL or not Path(BINARY).is_file() or not Path(MODEL).is_file():
        raise HaasError("config_invalid", "HAAS_GGUF_BIN / HAAS_GGUF_MODEL are not set to existing files",
                        status_code=503)
    return HaasGguf(Path(BINARY), Path(MODEL), threads=THREADS, mode=MODE)


async def _save_upload(file: UploadFile, dst: Path) -> None:
    size = 0
    with dst.open("wb") as out:
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_UPLOAD_BYTES:
                raise HaasError("audio_too_large", "uploaded audio exceeds HAAS_MAX_UPLOAD_BYTES", status_code=413)
            out.write(chunk)


def _error(exc: HaasError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)})


@app.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "model": Path(MODEL).name if MODEL else None,
        "binary_ready": bool(BINARY) and Path(BINARY).is_file(),
        "model_ready": bool(MODEL) and Path(MODEL).is_file(),
        "busy": _busy.locked(),
        "live": {
            "enabled": LIVE_ENABLED,
            "models": sorted(LIVE_MODELS),
            "decoder_running": _live_decoder is not None and _live_decoder.running,
        },
    }


def _speech_turns(audio: np.ndarray) -> list:
    """Diarizer turns with slivers dropped, as transcribe_file uses them."""
    raw = diarizer_mod.shared(device=DIARIZER_DEVICE)(audio, SAMPLE_RATE)
    return merge_turns(t for t in merge_turns(raw) if t.end - t.start >= MIN_TURN_SECONDS)


def _relay(response: httpx.Response) -> JSONResponse:
    try:
        content = response.json()
    except ValueError:
        content = {"detail": {"code": "provider_error", "message": response.text[:500]}}
    return JSONResponse(status_code=response.status_code, content=content)


async def _bridged(request: Request, file: UploadFile) -> JSONResponse | dict:
    """Diarize, send only the speech upstream, map the answer back (see bridge.py)."""
    form = await request.form()
    fields = {key: value for key, value in form.multi_items() if isinstance(value, str)}
    headers = {name: request.headers[name] for name in _FORWARDED_HEADERS if name in request.headers}
    tmp = Path(tempfile.mkdtemp(prefix="haas-bridge-"))
    started = time.monotonic()
    try:
        src = tmp / ("upload" + (Path(file.filename or "").suffix or ".wav"))
        try:
            await _save_upload(file, src)
        except HaasError as exc:
            raise _error(exc) from exc
        send_path, send_name = src, file.filename or "recording.wav"
        pieces, turns, duration = [], [], 0.0
        async with _busy:
            try:
                wav = tmp / "audio.wav"
                await asyncio.to_thread(decode_audio, src, wav)
                audio, _rate = await asyncio.to_thread(sf.read, str(wav), dtype="float32")
                duration = len(audio) / SAMPLE_RATE
                turns = await asyncio.to_thread(_speech_turns, audio)
                # Without turns there is no speaker to give: pass the recording on as it is.
                pieces = bridge.plan_pieces(turns, duration, level=bridge.frame_levels(audio)) if turns else []
                if pieces:
                    speech = tmp / "speech.wav"
                    await asyncio.to_thread(sf.write, str(speech), bridge.build_condensed(audio, pieces),
                                            SAMPLE_RATE, subtype="PCM_16")
                    send_path, send_name = speech, "recording.wav"
            except Exception:
                # Today's behaviour is the fallback: the worker gets the recording as it is.
                logger.exception("bridge diarization failed; passing the recording on unchanged")
                pieces, turns = [], []
        diarized_at = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT) as client:
                with send_path.open("rb") as audio_file:
                    response = await client.post(
                        UPSTREAM_URL,
                        files={"file": (send_name, audio_file, "audio/wav")},
                        data=fields,
                        headers=headers,
                    )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            logger.warning("bridge upstream unreachable: %s", type(exc).__name__)
            return JSONResponse(status_code=503, content={"detail": {
                "code": "upstream_unavailable", "message": "transcription worker is unreachable"}})
        except httpx.HTTPError as exc:
            # The worker may have been billed; meeting-api decides what to do.
            logger.warning("bridge upstream result unknown: %s", type(exc).__name__)
            return JSONResponse(status_code=504, content={"detail": {
                "code": "unknown_manual_reconcile", "message": "transcription worker result is unknown"}})
        if response.status_code != 200:
            logger.warning("bridge upstream status=%s", response.status_code)
            return _relay(response)
        result = response.json()
        if not pieces:
            return result
        remapped = bridge.remap_result(result, pieces, turns, duration=duration)
        remapped["bridge"] = {
            "diarizer": diarizer_mod.DEFAULT_MODEL,
            "speakers": len({s.get("speaker") for s in remapped["segments"]} - {None}),
            "recording_seconds": round(duration, 3),
            "sent_seconds": round(bridge.condensed_duration(pieces, duration), 3),
        }
        logger.info(
            "bridge ok recording=%.0fs sent=%.0fs segments=%d speakers=%d diarize=%.1fs upstream=%.1fs",
            duration, remapped["bridge"]["sent_seconds"], len(remapped["segments"]),
            remapped["bridge"]["speakers"], diarized_at - started, time.monotonic() - diarized_at,
        )
        return remapped
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _live_audio(data: bytes, tmp_dir: Path) -> np.ndarray:
    """Mono float32 at 16 kHz. The Bot sends 16 kHz WAV; anything else goes through ffmpeg."""
    try:
        audio, rate = sf.read(io.BytesIO(data), dtype="float32", always_2d=False)
        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        if rate == SAMPLE_RATE:
            return np.ascontiguousarray(audio, dtype=np.float32)
    except Exception:
        pass
    src, wav = tmp_dir / "upload.bin", tmp_dir / "audio.wav"
    src.write_bytes(data)
    decode_audio(src, wav, timeout=30.0)
    audio, _ = sf.read(str(wav), dtype="float32")
    return audio


def _live_transcribe(data: bytes) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="haas-live-"))
    try:
        audio = _live_audio(data, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if len(audio) > realtime.MAX_REQUEST_SECONDS * SAMPLE_RATE:
        raise HaasError("audio_too_long", f"live requests take at most {realtime.MAX_REQUEST_SECONDS:.0f} s",
                        status_code=413)
    return realtime.transcribe(_live(), audio)


async def _live_request(request: Request, file: UploadFile, language: Optional[str]) -> dict:
    _require_token(request, [API_TOKEN, LIVE_TOKEN])
    if not LIVE_ENABLED:
        raise HTTPException(status_code=503, detail={"code": "live_disabled",
                                                     "message": "HAAS_CLIPD_BIN is not set"})
    if language and language.lower() not in {"ja", "jpn", "japanese", "auto"}:
        raise HTTPException(status_code=422, detail={"code": "language_unsupported",
                                                     "message": "Haas-ja transcribes Japanese only"})
    limit = int(realtime.MAX_REQUEST_SECONDS * SAMPLE_RATE * 4) + 65536
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(status_code=413, detail={"code": "audio_too_large",
                                                     "message": "live requests take at most 60 s of audio"})
    started = time.monotonic()
    try:
        result = await asyncio.to_thread(_live_transcribe, data)
    except (HaasError, realtime.DecoderError) as exc:
        _live_stats["errors"] += 1
        code = exc.code if isinstance(exc, HaasError) else "asr_failed"
        status = exc.status_code if isinstance(exc, HaasError) else 503
        logger.warning("live transcription failed code=%s: %s", code, exc)
        raise HTTPException(status_code=status, detail={"code": code, "message": str(exc)}) from exc
    elapsed = time.monotonic() - started
    _live_stats["requests"] += 1
    _live_stats["audio_seconds"] += result["duration"]
    _live_stats["elapsed"] += elapsed
    logger.debug("live ok duration=%.1fs segments=%d elapsed=%.3fs",
                 result["duration"], len(result["segments"]), elapsed)
    if time.monotonic() - _live_stats["since"] >= LIVE_STATS_EVERY:
        decoder = _live()
        logger.info("live stats requests=%d audio=%.0fs decoded=%.0fs cache_hits=%d mean=%.0fms errors=%d",
                    _live_stats["requests"], _live_stats["audio_seconds"], decoder.decoded_seconds,
                    decoder.cache_hits, 1000 * _live_stats["elapsed"] / max(1, _live_stats["requests"]),
                    _live_stats["errors"])
        _live_stats.update(requests=0, audio_seconds=0.0, elapsed=0.0, errors=0, since=time.monotonic())
    return result


@app.post("/v1/audio/transcriptions")
async def transcriptions(
    request: Request,
    file: UploadFile = File(...),
    model: str = Form(...),
    language: Optional[str] = Form(None),
    prompt: Optional[str] = Form(None),
):
    if UPSTREAM_URL and model.lower().startswith(BRIDGED_PREFIX):
        # The worker checks the caller's own credential; this service holds none.
        return await _bridged(request, file)
    if model.lower() in LIVE_MODELS:
        return await _live_request(request, file, language)
    _check_token(request)
    if not model.lower().startswith(MODEL_PREFIX):
        raise HTTPException(status_code=400, detail={"code": "model_unsupported",
                                                     "message": f"model must start with {MODEL_PREFIX!r}"})
    if language and language.lower() not in {"ja", "jpn", "japanese"}:
        raise HTTPException(status_code=422, detail={"code": "language_unsupported",
                                                     "message": "Haas-ja transcribes Japanese only"})
    tmp = Path(tempfile.mkdtemp(prefix="haas-req-"))
    started = time.monotonic()
    try:
        async with _busy:
            try:
                src = tmp / ("upload" + (Path(file.filename or "").suffix or ".bin"))
                await _save_upload(file, src)
                wav = tmp / "audio.wav"
                await asyncio.to_thread(decode_audio, src, wav)
                result = await asyncio.to_thread(
                    transcribe_file, wav,
                    diarize=diarizer_mod.shared(device=DIARIZER_DEVICE),
                    asr=_asr(),
                    words=vocabulary_from_prompt(prompt),
                )
            except HaasError as exc:
                logger.warning("haas transcription failed code=%s", exc.code)
                raise _error(exc) from exc
        logger.info("haas transcription ok duration=%.0fs segments=%d speakers=%d elapsed=%.1fs",
                    result["duration"], len(result["segments"]),
                    len({s["speaker"] for s in result["segments"]}), time.monotonic() - started)
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@app.post("/v1/audio/diarize")
async def diarize(request: Request, file: UploadFile = File(...), _auth: None = Depends(_check_token)):
    tmp = Path(tempfile.mkdtemp(prefix="haas-diar-"))
    try:
        async with _busy:
            try:
                src = tmp / ("upload" + (Path(file.filename or "").suffix or ".bin"))
                await _save_upload(file, src)
                wav = tmp / "audio.wav"
                await asyncio.to_thread(decode_audio, src, wav)
                audio, rate = sf.read(str(wav), dtype="float32")
                turns = merge_turns(await asyncio.to_thread(diarizer_mod.shared(device=DIARIZER_DEVICE), audio))
            except HaasError as exc:
                raise _error(exc) from exc
        return {"duration": len(audio) / rate,
                "turns": [{"start": t.start, "end": t.end, "speaker": t.speaker} for t in turns]}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
