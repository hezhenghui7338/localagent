"""PCM / WAV helpers for the listen pipeline."""

from __future__ import annotations

import io
import struct
import wave
from pathlib import Path

import numpy as np

from localagent import config


def sample_rate() -> int:
    return int(config.LISTEN_SAMPLE_RATE or 16000)


def float32_to_int16(audio: np.ndarray) -> np.ndarray:
    clipped = np.clip(audio.astype(np.float32), -1.0, 1.0)
    return (clipped * 32767.0).astype(np.int16)


def int16_to_float32(audio: np.ndarray) -> np.ndarray:
    return audio.astype(np.float32) / 32768.0


def pcm16_to_wav_bytes(pcm: np.ndarray, *, sr: int | None = None) -> bytes:
    """Encode mono int16/float32 PCM as WAV bytes."""
    sr = sr or sample_rate()
    if pcm.dtype != np.int16:
        pcm = float32_to_int16(np.asarray(pcm).reshape(-1))
    else:
        pcm = np.asarray(pcm).reshape(-1)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def write_wav(path: Path, pcm: np.ndarray, *, sr: int | None = None) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pcm16_to_wav_bytes(pcm, sr=sr))
    return path


def rms_energy(audio: np.ndarray) -> float:
    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return 0.0
    if arr.dtype == np.int16 or np.max(np.abs(arr)) > 1.5:
        arr = int16_to_float32(arr.astype(np.int16))
    return float(np.sqrt(np.mean(np.square(arr)) + 1e-12))


def spectral_flatness(audio: np.ndarray, *, sr: int | None = None) -> float:
    """0 = tonal (speech/music peaky), 1 = noise-like. Used as a weak music cue."""
    sr = sr or sample_rate()
    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    if arr.size < 256:
        return 0.5
    if np.max(np.abs(arr)) > 1.5:
        arr = int16_to_float32(arr.astype(np.int16))
    # Hann windowed magnitude spectrum
    n = min(arr.size, sr)  # up to 1s
    chunk = arr[:n]
    window = np.hanning(chunk.size).astype(np.float32)
    spec = np.abs(np.fft.rfft(chunk * window)) + 1e-12
    log_mean = float(np.mean(np.log(spec)))
    geom = float(np.exp(log_mean))
    arith = float(np.mean(spec))
    return float(np.clip(geom / arith, 0.0, 1.0))


def zero_crossing_rate(audio: np.ndarray) -> float:
    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    if arr.size < 2:
        return 0.0
    if np.max(np.abs(arr)) > 1.5:
        arr = int16_to_float32(arr.astype(np.int16))
    signs = np.sign(arr)
    signs[signs == 0] = 1
    return float(np.mean(signs[:-1] != signs[1:]))
