"""agent-voice-design: Qwen3-TTS 12Hz-1.7B-VoiceDesign over HTTP (via CrispASR).

One endpooint family, single-flight (CrispASR VoiceDesign is multi-threaded CPU-heavy):

  GET  /health            liveness/readiness (200 ok, 503 not ready)
  GET  /info              static service info + defaults
  POST /design            {instruct, text?, language?, seed?, speed?, format?, as_json?}
  POST /tts               same as /design but text is required
  POST /v1/audio/speech   OpenAI-compatible {input, instructions, ...}

Design notes:
- Each request runs one ``crispasr --backend qwen3-tts-1.7b-voicedesign`` subprocess in a
  temp directory, so memory is released between requests and a hung synthesis can be
  killed cleanly. Requests are serialized by a gate (one synthesis at a time).
- Defaults keep CrispASR's AI watermark / C2PA provenance metadata intact. Do not add
  flags to strip them.
"""

from __future__ import annotations

import base64
import hmac
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import wave
from contextlib import asynccontextmanager, contextmanager
from typing import Any, Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

SERVICE_NAME = "agent-voice-design"
SERVICE_VERSION = "0.1.0"
BACKEND = "qwen3-tts-1.7b-voicedesign"

# --------------------------------------------------------------------------- config
CRISPASR_BIN = os.environ.get("CRISPASR_BIN", "/opt/crispasr/crispasr")
MODEL_DIR = os.environ.get("VOICE_DESIGN_MODEL_DIR", "/models")
MODEL_PATH = os.environ.get(
    "VOICE_DESIGN_MODEL",
    os.path.join(MODEL_DIR, "qwen3-tts-12hz-1.7b-voicedesign-q8_0.gguf"),
)
CODEC_PATH = os.environ.get(
    "VOICE_DESIGN_CODEC",
    os.path.join(MODEL_DIR, "qwen3-tts-tokenizer-12hz.gguf"),
)
THREADS = int(os.environ.get("VOICE_DESIGN_THREADS", "16"))
TIMEOUT = float(os.environ.get("VOICE_DESIGN_TIMEOUT", "1800"))
MAX_TEXT_CHARS = int(os.environ.get("VOICE_DESIGN_MAX_TEXT_CHARS", "300"))
MAX_INSTRUCT_CHARS = int(os.environ.get("VOICE_DESIGN_MAX_INSTRUCT_CHARS", "600"))
DEFAULT_SEED = int(os.environ.get("VOICE_DESIGN_DEFAULT_SEED", "42"))
DEFAULT_LANG = os.environ.get("VOICE_DESIGN_DEFAULT_LANG", "").strip().lower()
API_KEY = os.environ.get("VOICE_DESIGN_API_KEY", "")
KV_QUANT = os.environ.get("CRISPASR_KV_QUANT", "").strip()

SUPPORTED_LANGUAGES = ["zh", "en", "ja", "ko", "de", "fr", "ru", "pt", "es", "it"]
_LANG_ALIASES = {
    "zh": "zh", "chinese": "zh", "zh-cn": "zh", "zh-tw": "zh", "cmn": "zh",
    "en": "en", "english": "en",
    "ja": "ja", "japanese": "ja",
    "ko": "ko", "korean": "ko",
    "de": "de", "german": "de",
    "fr": "fr", "french": "fr",
    "ru": "ru", "russian": "ru",
    "pt": "pt", "portuguese": "pt",
    "es": "es", "spanish": "es",
    "it": "it", "italian": "it",
}

PREVIEW_TEXT = {
    "zh": "你好，我是你的新声音。希望这个声音能陪你讲好每一个故事。",
    "en": "Hello, this is my new voice. I hope it can help tell your story.",
}


def _default_preview_text(language: Optional[str]) -> str:
    return PREVIEW_TEXT["en"] if language == "en" else PREVIEW_TEXT["zh"]


def _normalize_language(value: Optional[str]) -> Optional[str]:
    raw = (value or "").strip().lower()
    if not raw or raw == "auto":
        raw = DEFAULT_LANG
    if not raw or raw == "auto":
        return None
    lang = _LANG_ALIASES.get(raw)
    if lang is None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"unsupported language {value!r}; supported: "
                f"{', '.join(SUPPORTED_LANGUAGES)} (or 'auto')"
            ),
        )
    return lang


def _missing_assets() -> list[str]:
    missing: list[str] = []
    if not (os.path.isfile(CRISPASR_BIN) and os.access(CRISPASR_BIN, os.X_OK)):
        missing.append(f"crispasr binary: {CRISPASR_BIN}")
    if not os.path.isfile(MODEL_PATH):
        missing.append(f"model: {MODEL_PATH}")
    if not os.path.isfile(CODEC_PATH):
        missing.append(f"codec model: {CODEC_PATH}")
    return missing


# --------------------------------------------------------------------------- auth
def require_api_key(
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
) -> None:
    if not API_KEY:
        return
    supplied = x_api_key or ""
    if not supplied and authorization and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    if not hmac.compare_digest(supplied.encode("utf-8"), API_KEY.encode("utf-8")):
        raise HTTPException(
            status_code=401,
            detail="invalid or missing API key (send X-API-Key or Authorization: Bearer)",
        )


# --------------------------------------------------------------------------- gate
class SynthesisGate:
    """Single-flight gate: one synthesis at a time, with waiting/busy counters."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = threading.Lock()
        self.busy = False
        self.waiting = 0

    @contextmanager
    def slot(self):
        with self._state:
            self.waiting += 1
        acquired = False
        try:
            self._lock.acquire()
            acquired = True
            with self._state:
                self.waiting -= 1
                self.busy = True
            try:
                yield
            finally:
                with self._state:
                    self.busy = False
        finally:
            if acquired:
                self._lock.release()
            else:
                with self._state:
                    self.waiting -= 1


GATE = SynthesisGate()
_proc_lock = threading.Lock()
_active_proc: Optional[subprocess.Popen] = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    # Best-effort: stop an in-flight synthesis on shutdown instead of orphaning it.
    with _proc_lock:
        proc = _active_proc
    if proc is not None and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass


app = FastAPI(
    title=SERVICE_NAME,
    version=SERVICE_VERSION,
    description=(
        "Qwen3-TTS 12Hz-1.7B-VoiceDesign (CrispASR backend) HTTP wrapper: "
        "free-form voice description + text -> speech."
    ),
    lifespan=lifespan,
)


# --------------------------------------------------------------------------- models
class DesignRequest(BaseModel):
    instruct: str = Field(
        ...,
        min_length=1,
        max_length=MAX_INSTRUCT_CHARS,
        description="Natural-language voice description (e.g. 'A warm, clear 30-year-old female narrator...')",
    )
    text: Optional[str] = Field(
        default=None,
        description="Text to speak. Omit to synthesize the built-in preview line for the language.",
    )
    language: Optional[str] = Field(
        default=None,
        description=f"Output language: {', '.join(SUPPORTED_LANGUAGES)} or auto. Defaults to server default (auto).",
    )
    seed: Optional[int] = Field(
        default=None,
        ge=0,
        le=2_147_483_647,
        description="Sampling seed. Vary it to audition different candidate voices for the same description.",
    )
    speed: Optional[float] = Field(
        default=None,
        ge=0.5,
        le=2.0,
        description="Optional post-synthesis tempo factor (ffmpeg atempo, pitch-preserving). 1.0 = raw model output.",
    )
    format: Literal["wav", "mp3"] = "wav"
    as_json: bool = Field(
        default=False,
        description="Return JSON envelope with base64 audio + metadata instead of raw audio bytes.",
    )


class TtsRequest(DesignRequest):
    text: str = Field(..., min_length=1, description="Text to speak.")


class SpeechRequest(BaseModel):
    model: Optional[str] = None
    input: str = Field(..., min_length=1, description="Text to speak (OpenAI field name).")
    instructions: Optional[str] = Field(
        default=None,
        description="Voice description (required for VoiceDesign; maps to `instruct`).",
    )
    voice: Optional[str] = Field(
        default=None,
        description="Ignored for compatibility with OpenAI clients (VoiceDesign has no preset voices).",
    )
    language: Optional[str] = None
    seed: Optional[int] = Field(default=None, ge=0, le=2_147_483_647)
    speed: Optional[float] = Field(default=None, ge=0.5, le=2.0)
    response_format: str = "wav"
    as_json: bool = False


# --------------------------------------------------------------------------- audio utils
def _wav_info(path: str) -> tuple[int, int, float]:
    with wave.open(path, "rb") as w:
        sr = w.getframerate()
        ch = w.getnchannels()
        frames = w.getnframes()
    duration = frames / float(sr) if sr else 0.0
    return sr, ch, duration


def _ffmpeg(args: list[str]) -> None:
    if shutil.which("ffmpeg") is None:
        raise HTTPException(status_code=500, detail="ffmpeg not found in PATH")
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail=f"ffmpeg failed (exit {proc.returncode}): {(proc.stderr or '').strip()[-800:]}",
        )


def _prepare_audio(
    wav_path: str, fmt: str, speed: Optional[float], workdir: str
) -> tuple[str, str, str]:
    """Apply optional tempo change and container conversion. Returns (path, media_type, fmt)."""
    cur = wav_path
    if speed is not None and abs(speed - 1.0) > 1e-3:
        sped = os.path.join(workdir, "sped.wav")
        _ffmpeg(
            [
                "-i", cur,
                "-filter:a", f"atempo={speed:.4f}",
                "-c:a", "pcm_s16le",
                sped,
            ]
        )
        cur = sped
    if fmt == "wav":
        return cur, "audio/wav", "wav"
    mp3 = os.path.join(workdir, "out.mp3")
    _ffmpeg(["-i", cur, "-c:a", "libmp3lame", "-q:a", "3", mp3])
    return mp3, "audio/mpeg", "mp3"


def _run_crispasr(
    *, instruct: str, text: str, language: Optional[str], seed: int, out_wav: str
) -> float:
    """Run one CrispASR VoiceDesign synthesis. Returns elapsed seconds."""
    global _active_proc
    cmd = [
        CRISPASR_BIN,
        "--backend", BACKEND,
        "-m", MODEL_PATH,
        "--codec-model", CODEC_PATH,
        "-t", str(THREADS),
        "--seed", str(seed),
    ]
    if language:
        cmd += ["-l", language]
    cmd += ["--instruct", instruct, "--tts", text, "--tts-output", out_wav]

    env = os.environ.copy()
    if KV_QUANT:
        env["CRISPASR_KV_QUANT"] = KV_QUANT
    else:
        env.pop("CRISPASR_KV_QUANT", None)

    t0 = time.monotonic()
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail=f"crispasr binary not found: {CRISPASR_BIN}")
    with _proc_lock:
        _active_proc = proc
    try:
        try:
            stdout, stderr = proc.communicate(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                proc.communicate(timeout=10)
            except Exception:
                pass
            raise HTTPException(
                status_code=504,
                detail=f"synthesis timed out after {TIMEOUT:.0f}s (see VOICE_DESIGN_TIMEOUT)",
            )
    finally:
        with _proc_lock:
            if _active_proc is proc:
                _active_proc = None

    elapsed = time.monotonic() - t0
    if proc.returncode != 0 or not os.path.isfile(out_wav):
        tail = ((stderr or "") + ("\n" + stdout if stdout else "")).strip()[-1500:]
        raise HTTPException(
            status_code=500,
            detail=f"crispasr failed (exit {proc.returncode}): {tail}",
        )
    return elapsed


def _execute_design(
    *,
    instruct: str,
    text: Optional[str],
    language: Optional[str],
    seed: Optional[int],
    speed: Optional[float],
    fmt: str,
    as_json: bool,
    require_text: bool,
) -> Response:
    missing = _missing_assets()
    if missing:
        raise HTTPException(
            status_code=503,
            detail="service not ready; missing: " + "; ".join(missing),
        )

    instruct = (instruct or "").strip()
    if not instruct:
        raise HTTPException(status_code=400, detail="instruct must not be empty")
    if len(instruct) > MAX_INSTRUCT_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"instruct too long ({len(instruct)} chars > {MAX_INSTRUCT_CHARS})",
        )

    lang = _normalize_language(language)

    text = (text or "").strip() if text is not None else ""
    if not text:
        if require_text:
            raise HTTPException(status_code=400, detail="text must not be empty")
        text = _default_preview_text(lang)
    if len(text) > MAX_TEXT_CHARS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"text too long ({len(text)} chars > {MAX_TEXT_CHARS}); "
                "VoiceDesign is meant for short preview lines — raise VOICE_DESIGN_MAX_TEXT_CHARS "
                "or design a reference clip and let the VoxCPM service narrate long text"
            ),
        )

    use_seed = DEFAULT_SEED if seed is None else seed

    with GATE.slot():
        with tempfile.TemporaryDirectory(prefix="voice-design-") as workdir:
            raw_wav = os.path.join(workdir, "raw.wav")
            elapsed = _run_crispasr(
                instruct=instruct,
                text=text,
                language=lang,
                seed=use_seed,
                out_wav=raw_wav,
            )
            out_path, media_type, out_fmt = _prepare_audio(raw_wav, fmt, speed, workdir)
            sr, ch, duration = _wav_info(raw_wav)
            if speed is not None and abs(speed - 1.0) > 1e-3:
                duration = duration / speed
            with open(out_path, "rb") as f:
                audio_bytes = f.read()

    meta: dict[str, Any] = {
        "service": SERVICE_NAME,
        "model": os.path.basename(MODEL_PATH),
        "backend": BACKEND,
        "format": out_fmt,
        "sample_rate": sr,
        "channels": ch,
        "duration_s": round(duration, 3),
        "seed": use_seed,
        "language": lang or "auto",
        "instruct": instruct,
        "text": text,
        "speed": speed if speed is not None else 1.0,
        "elapsed_s": round(elapsed, 2),
    }

    if as_json:
        payload = dict(meta)
        payload["audio_b64"] = base64.b64encode(audio_bytes).decode("ascii")
        return JSONResponse(payload)

    headers = {
        "X-Voice-Design-Seed": str(use_seed),
        "X-Voice-Design-Duration-S": f"{duration:.3f}",
        "X-Voice-Design-Sample-Rate": str(sr),
        "X-Voice-Design-Elapsed-S": f"{elapsed:.2f}",
        "X-Voice-Design-Language": lang or "auto",
        "X-Voice-Design-Text-B64": base64.b64encode(text.encode("utf-8")).decode("ascii"),
        "Content-Disposition": f'inline; filename="voice-design.{out_fmt}"',
    }
    return Response(content=audio_bytes, media_type=media_type, headers=headers)


# --------------------------------------------------------------------------- routes
@app.get("/health")
def health():
    missing = _missing_assets()
    body = {
        "status": "ok" if not missing else "not_ready",
        "service": SERVICE_NAME,
        "version": SERVICE_VERSION,
        "backend": BACKEND,
        "model": MODEL_PATH,
        "codec": CODEC_PATH,
        "binary": CRISPASR_BIN,
        "missing": missing,
        "busy": GATE.busy,
        "waiting": GATE.waiting,
        "threads": THREADS,
        "auth_required": bool(API_KEY),
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "timeout_s": TIMEOUT,
        "max_text_chars": MAX_TEXT_CHARS,
    }
    if missing:
        return JSONResponse(status_code=503, content=body)
    return body


@app.get("/info")
def info():
    return {
        "service": SERVICE_NAME,
        "version": SERVICE_VERSION,
        "backend": BACKEND,
        "description": "Qwen3-TTS 1.7B VoiceDesign: voice description + text -> speech.",
        "model": os.path.basename(MODEL_PATH),
        "sample_rate": 24000,
        "channels": 1,
        "languages": SUPPORTED_LANGUAGES,
        "default_language": DEFAULT_LANG or "auto",
        "default_seed": DEFAULT_SEED,
        "default_preview_text": PREVIEW_TEXT,
        "max_text_chars": MAX_TEXT_CHARS,
        "max_instruct_chars": MAX_INSTRUCT_CHARS,
        "max_speed": [0.5, 2.0],
        "formats": ["wav", "mp3"],
        "threads": THREADS,
        "timeout_s": TIMEOUT,
        "auth_required": bool(API_KEY),
        "endpoints": [
            "GET /health",
            "GET /info",
            "POST /design",
            "POST /tts",
            "POST /v1/audio/speech",
        ],
        "capabilities": {
            "voice_design": True,
            "reference_audio_cloning": False,
            "preset_voices": False,
            "note": (
                "VoiceDesign does not clone a reference speaker. For cloning/narration use the "
                "VoxCPM service; design a reference clip here, then clone it there."
            ),
        },
    }


@app.post("/design", dependencies=[Depends(require_api_key)])
def design(req: DesignRequest):
    return _execute_design(
        instruct=req.instruct,
        text=req.text,
        language=req.language,
        seed=req.seed,
        speed=req.speed,
        fmt=req.format,
        as_json=req.as_json,
        require_text=False,
    )


@app.post("/tts", dependencies=[Depends(require_api_key)])
def tts(req: TtsRequest):
    return _execute_design(
        instruct=req.instruct,
        text=req.text,
        language=req.language,
        seed=req.seed,
        speed=req.speed,
        fmt=req.format,
        as_json=req.as_json,
        require_text=True,
    )


@app.post("/v1/audio/speech", dependencies=[Depends(require_api_key)])
def openai_speech(req: SpeechRequest):
    if not (req.instructions or "").strip():
        raise HTTPException(
            status_code=400,
            detail=(
                "instructions is required: describe the voice you want "
                "(e.g. 'A warm, clear 30-year-old female narrator')."
            ),
        )
    fmt = (req.response_format or "wav").strip().lower()
    if fmt == "mp3":
        fmt = "mp3"
    elif fmt == "wav":
        fmt = "wav"
    else:
        raise HTTPException(
            status_code=400,
            detail=f"unsupported response_format {req.response_format!r}; supported: wav, mp3",
        )
    return _execute_design(
        instruct=req.instructions,
        text=req.input,
        language=req.language,
        seed=req.seed,
        speed=req.speed,
        fmt=fmt,
        as_json=req.as_json,
        require_text=True,
    )
