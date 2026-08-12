"""Multi-backend ASR: qwen-asr (default) → faster-whisper → Ollama (auto fallback)."""

from __future__ import annotations

import base64
import logging
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import httpx
import numpy as np

from localagent import config
from localagent.listen.asr.quality import (
    is_junk_transcript,
    language_for_qwen,
    language_for_whisper,
    resolve_asr_language,
)
from localagent.listen.audio_util import pcm16_to_wav_bytes, sample_rate, write_wav

logger = logging.getLogger(__name__)

_QWEN: tuple[str, object] | None = None
_WHISPER: tuple[str, object] | None = None
# Backends that failed this process (auto mode skips them).
_FAILED_BACKENDS: set[str] = set()
_LAST_BACKEND_ERROR: str = ""


@dataclass
class AsrResult:
    text: str
    lang: str = ""
    backend: str = ""
    no_speech_prob: float | None = None


def asr_status_summary() -> str:
    """One-line status for `la listen status`."""
    backend = (config.LISTEN_ASR_BACKEND or "qwen_asr").lower()
    lang = config.LISTEN_ASR_LANGUAGE or "zh"
    whisper = config.LISTEN_WHISPER_MODEL or "small"
    beam = int(getattr(config, "LISTEN_WHISPER_BEAM_SIZE", 1) or 1)
    compute = getattr(config, "LISTEN_WHISPER_COMPUTE_TYPE", "int8") or "int8"
    model = (config.LISTEN_ASR_MODEL or "").strip()
    prompt = (config.LISTEN_ASR_PROMPT or "").strip()
    prompt_bit = f" prompt={prompt[:40]}…" if len(prompt) > 40 else (f" prompt={prompt}" if prompt else "")
    skip = ",".join(sorted(_FAILED_BACKENDS)) if _FAILED_BACKENDS else "-"
    err = (_LAST_BACKEND_ERROR or "").strip()
    err_bit = f" last_err={err[:120]}" if err else ""
    return (
        f"backend={backend} model={model or '-'} whisper={whisper} "
        f"beam={beam} compute={compute} lang={lang} "
        f"max_utt={config.LISTEN_MAX_UTTERANCE_SEC}s skip={skip}{prompt_bit}{err_bit}"
    )


def _asr_prompt() -> str:
    return (getattr(config, "LISTEN_ASR_PROMPT", "") or "").strip()


def _hf_qwen_model_id() -> str:
    model_id = (config.LISTEN_ASR_MODEL or "Qwen/Qwen3-ASR-0.6B").strip()
    # Ollama-style tags are not valid HF ids for qwen-asr.
    if not model_id or ":" in model_id.split("/")[-1]:
        model_id = "Qwen/Qwen3-ASR-0.6B"
    elif model_id.lower().startswith("yangzhang"):
        model_id = "Qwen/Qwen3-ASR-0.6B"
    # Prefer a local ModelScope/HF snapshot when env still points at the HF id.
    if model_id in ("Qwen/Qwen3-ASR-0.6B", "Qwen3-ASR-0.6B"):
        local = Path(config.LISTEN_MODELS_DIR) / "Qwen3-ASR-0.6B"
        if local.is_dir() and (local / "config.json").is_file():
            return str(local)
    return model_id


def _record_backend_failure(msg: str, *, blacklist: bool, name: str) -> None:
    global _LAST_BACKEND_ERROR  # noqa: PLW0603
    _LAST_BACKEND_ERROR = msg
    logger.info("ASR backend failed — %s", msg)
    print(f"[listen] ASR backend failed — {msg}", file=sys.stderr, flush=True)
    if blacklist:
        _FAILED_BACKENDS.add(name)


def transcribe_pcm(pcm: np.ndarray, *, sr: int | None = None) -> AsrResult:
    """Transcribe mono PCM (float32 or int16)."""
    sr = sr or sample_rate()
    backend = (config.LISTEN_ASR_BACKEND or "qwen_asr").lower()
    wav = pcm16_to_wav_bytes(pcm, sr=sr)
    errors: list[str] = []

    if backend == "auto":
        order = ["qwen_asr", "faster_whisper", "ollama"]
    else:
        order = [backend]

    for name in order:
        if backend == "auto" and name in _FAILED_BACKENDS:
            continue
        try:
            if name == "ollama":
                result = _transcribe_ollama(wav)
            elif name == "qwen_asr":
                result = _transcribe_qwen_asr(pcm, sr=sr)
            elif name in ("faster_whisper", "whisper"):
                result = _transcribe_faster_whisper(pcm, sr=sr)
            else:
                raise RuntimeError(f"unknown ASR backend: {name}")
            if is_junk_transcript(
                result.text,
                lang=result.lang,
                no_speech_prob=result.no_speech_prob,
                no_speech_threshold=float(config.LISTEN_ASR_NO_SPEECH_THRESHOLD),
            ):
                logger.info("ASR junk dropped (%s): %r", result.backend, result.text[:80])
                return AsrResult(text="", lang=result.lang, backend=result.backend + ":junk")
            return result
        except Exception as exc:  # noqa: BLE001
            msg = f"{name}: {exc}"
            errors.append(msg)
            _record_backend_failure(msg, blacklist=(backend == "auto"), name=name)
            if backend != "auto":
                break

    tip = (
        "Tip: pip install 'la-localagent[listen]' (needs qwen-asr + torch). "
        "Or set LA_ASR_BACKEND=auto to allow faster-whisper fallback."
    )
    raise RuntimeError("ASR failed for all backends. " + "; ".join(errors) + ". " + tip)


def _transcribe_ollama(wav: bytes) -> AsrResult:
    model = (config.LISTEN_ASR_MODEL or "").strip()
    if not model:
        raise RuntimeError("LA_ASR_MODEL is empty")
    base_url = (config.OLLAMA_BASE_URL or "http://localhost:11434").rstrip("/")
    b64 = base64.b64encode(wav).decode("ascii")
    keep_alive = config.LISTEN_ASR_KEEP_ALIVE or "30s"
    timeout = float(config.LISTEN_ASR_TIMEOUT or 120)

    try:
        with httpx.Client(timeout=timeout) as client:
            files = {"file": ("utterance.wav", wav, "audio/wav")}
            data = {"model": model}
            resp = client.post(
                f"{base_url}/v1/audio/transcriptions", data=data, files=files
            )
            if resp.status_code < 400:
                payload = resp.json()
                text = str(payload.get("text") or "").strip()
                if text:
                    return AsrResult(text=text, backend="ollama:transcriptions")
            logger.debug(
                "ollama transcriptions %s: %s", resp.status_code, resp.text[:200]
            )
    except httpx.HTTPError as exc:
        logger.debug("ollama transcriptions http error: %s", exc)

    chat_url = f"{base_url}/api/chat"
    last_err = "no response"
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(
            chat_url,
            json={
                "model": model,
                "stream": False,
                "keep_alive": keep_alive,
                "think": False,
                "messages": [
                    {
                        "role": "user",
                        "content": "Transcribe the speech in this audio. Output only the transcript.",
                        "images": [b64],
                    }
                ],
                "options": {"temperature": 0.0, "num_predict": 512},
            },
        )
        if resp.status_code >= 400:
            last_err = f"{resp.status_code}: {resp.text[:240]}"
        else:
            data = resp.json()
            text = str((data.get("message") or {}).get("content") or "").strip()
            if text:
                return AsrResult(text=text, backend="ollama:chat_images")
            last_err = "empty content"
    raise RuntimeError(f"ollama ASR unsupported or empty ({last_err})")


def _qwen_device_and_dtype():
    """Pick device_map + dtype for Apple Silicon / CPU / CUDA."""
    import torch

    if torch.cuda.is_available():
        return "cuda:0", torch.bfloat16
    if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
        return "mps", torch.float16
    return "cpu", torch.float32


def _get_qwen_model(model_id: str):
    global _QWEN  # noqa: PLW0603
    if _QWEN is not None and _QWEN[0] == model_id:
        return _QWEN[1]
    from qwen_asr import Qwen3ASRModel  # type: ignore

    device_map, dtype = _qwen_device_and_dtype()
    msg = f"loading qwen-asr model {model_id} device={device_map} dtype={dtype}"
    logger.info(msg)
    print(f"[listen] {msg}", flush=True)
    try:
        model = Qwen3ASRModel.from_pretrained(
            model_id,
            dtype=dtype,
            device_map=device_map,
        )
    except TypeError:
        # Older qwen-asr without dtype/device_map kwargs.
        model = Qwen3ASRModel.from_pretrained(model_id)
    _QWEN = (model_id, model)
    return model


def _transcribe_qwen_asr(pcm: np.ndarray, *, sr: int) -> AsrResult:
    try:
        from qwen_asr import Qwen3ASRModel  # type: ignore  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            "qwen-asr not installed (uv sync --extra listen / pip install qwen-asr)"
        ) from exc

    model_id = _hf_qwen_model_id()
    arr = np.asarray(pcm, dtype=np.float32).reshape(-1)
    if arr.size and float(np.max(np.abs(arr))) > 1.5:
        arr = arr / 32768.0

    lang = language_for_qwen(resolve_asr_language(config.LISTEN_ASR_LANGUAGE))
    prompt = _asr_prompt() or None
    model = _get_qwen_model(model_id)

    kwargs: dict = {"audio": (arr, sr), "language": lang}
    # Newer qwen-asr accepts prompt / hotwords; tolerate older APIs.
    if prompt:
        try:
            results = model.transcribe(**kwargs, prompt=prompt)
        except TypeError:
            results = model.transcribe(**kwargs)
    else:
        results = model.transcribe(**kwargs)

    item = results[0] if results else None
    text = str(getattr(item, "text", "") or "").strip()
    out_lang = str(getattr(item, "language", "") or lang or "")
    return AsrResult(text=text, lang=out_lang, backend="qwen_asr")


def _transcribe_faster_whisper(pcm: np.ndarray, *, sr: int) -> AsrResult:
    try:
        from faster_whisper import WhisperModel  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "faster-whisper not installed; pip install 'la-localagent[listen]'"
        ) from exc

    model_size = (config.LISTEN_WHISPER_MODEL or "small").strip() or "small"
    compute = (getattr(config, "LISTEN_WHISPER_COMPUTE_TYPE", "int8") or "int8").strip()
    cache_key = f"{model_size}:{compute}"
    global _WHISPER  # noqa: PLW0603
    if _WHISPER is None or _WHISPER[0] != cache_key:
        logger.info("loading faster-whisper model %s compute=%s", model_size, compute)
        try:
            model_obj = WhisperModel(model_size, device="auto", compute_type=compute)
        except Exception:  # noqa: BLE001
            # Fall back if int8/auto combo unsupported on this build.
            model_obj = WhisperModel(model_size, device="cpu", compute_type="int8")
            compute = "int8"
            cache_key = f"{model_size}:{compute}"
        _WHISPER = (cache_key, model_obj)
    model = _WHISPER[1]

    lang = language_for_whisper(resolve_asr_language(config.LISTEN_ASR_LANGUAGE))
    beam = max(1, int(getattr(config, "LISTEN_WHISPER_BEAM_SIZE", 1) or 1))
    prompt = _asr_prompt() or None

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        write_wav(tmp_path, pcm, sr=sr)
        segments, info = model.transcribe(
            str(tmp_path),
            language=lang,
            beam_size=beam,
            vad_filter=True,
            condition_on_previous_text=False,
            initial_prompt=prompt,
        )
        parts: list[str] = []
        max_no_speech = 0.0
        for seg in segments:
            if not seg.text or not seg.text.strip():
                continue
            nsp = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
            max_no_speech = max(max_no_speech, nsp)
            if nsp >= float(config.LISTEN_ASR_NO_SPEECH_THRESHOLD):
                continue
            parts.append(seg.text.strip())
        text = " ".join(parts).strip()
        out_lang = str(getattr(info, "language", "") or lang or "")
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass
    return AsrResult(
        text=text,
        lang=out_lang,
        backend="faster_whisper",
        no_speech_prob=max_no_speech if max_no_speech > 0 else None,
    )
