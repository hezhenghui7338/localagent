"""PCM → L2-normalized speaker embedding (ONNX if present, else timbre stats)."""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path

import numpy as np

from localagent import config
from localagent.listen.audio_util import int16_to_float32, sample_rate

logger = logging.getLogger(__name__)

# Drop MFCC c0 (energy); keep c1..c19 mean+std (38) + F0(3) + spectral(2) = 43.
_N_MELS = 26
_N_MFCC = 20
_N_MFCC_KEEP = _N_MFCC - 1
_EMBED_DIM = _N_MFCC_KEEP * 2 + 3 + 2


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    va = np.asarray(a, dtype=np.float32).reshape(-1)
    vb = np.asarray(b, dtype=np.float32).reshape(-1)
    if va.size == 0 or vb.size == 0 or va.size != vb.size:
        return 0.0
    denom = float(np.linalg.norm(va) * np.linalg.norm(vb)) + 1e-12
    return float(np.dot(va, vb) / denom)


def _to_float_mono(audio: np.ndarray) -> np.ndarray:
    arr = np.asarray(audio).reshape(-1)
    if arr.dtype == np.int16 or (arr.size and float(np.max(np.abs(arr))) > 1.5):
        return int16_to_float32(arr.astype(np.int16))
    return arr.astype(np.float32)


def _hz_to_mel(hz: np.ndarray | float) -> np.ndarray | float:
    return 2595.0 * np.log10(1.0 + np.asarray(hz, dtype=np.float64) / 700.0)


def _mel_to_hz(mel: np.ndarray | float) -> np.ndarray | float:
    return 700.0 * (10.0 ** (np.asarray(mel, dtype=np.float64) / 2595.0) - 1.0)


def _mel_filterbank(sr: int, n_fft: int, n_mels: int = _N_MELS) -> np.ndarray:
    f_min, f_max = 0.0, float(sr) / 2.0
    mels = np.linspace(_hz_to_mel(f_min), _hz_to_mel(f_max), n_mels + 2)
    hz = _mel_to_hz(mels)
    bins = np.floor((n_fft + 1) * hz / sr).astype(int)
    fb = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float32)
    for i in range(n_mels):
        left, center, right = bins[i], bins[i + 1], bins[i + 2]
        if center <= left:
            center = left + 1
        if right <= center:
            right = center + 1
        for j in range(left, center):
            if center != left:
                fb[i, j] = (j - left) / (center - left)
        for j in range(center, right):
            if right != center:
                fb[i, j] = (right - j) / (right - center)
    return fb


def _dct_ii(x: np.ndarray, n_coeffs: int) -> np.ndarray:
    """Type-II DCT along last axis (orthonormal-ish for MFCC)."""
    n = x.shape[-1]
    out = np.zeros(x.shape[:-1] + (n_coeffs,), dtype=np.float32)
    for k in range(n_coeffs):
        weights = np.cos(np.pi * k * (np.arange(n) + 0.5) / n).astype(np.float32)
        out[..., k] = np.dot(x, weights)
    return out


def _f0_features(arr: np.ndarray, *, sr: int, frame_len: int, hop: int) -> np.ndarray:
    """Cheap autocorrelation F0: [mean_hz/300, std_hz/100, voiced_ratio]."""
    f0_min, f0_max = 70.0, 400.0
    min_lag = max(1, int(sr / f0_max))
    max_lag = min(frame_len - 1, int(sr / f0_min))
    if max_lag <= min_lag + 1:
        return np.zeros(3, dtype=np.float32)

    voiced: list[float] = []
    total = 0
    for start in range(0, arr.size - frame_len + 1, hop):
        frame = arr[start : start + frame_len]
        energy = float(np.mean(frame * frame))
        total += 1
        if energy < 1e-6:
            continue
        # Normalized autocorrelation via FFT
        n = 1
        while n < 2 * frame_len:
            n *= 2
        spec = np.fft.rfft(frame, n=n)
        acf = np.fft.irfft(spec * np.conj(spec), n=n)[:frame_len].astype(np.float32)
        if acf[0] <= 1e-12:
            continue
        acf = acf / acf[0]
        region = acf[min_lag : max_lag + 1]
        peak_i = int(np.argmax(region))
        peak = float(region[peak_i])
        if peak < 0.35:
            continue
        lag = min_lag + peak_i
        f0 = float(sr) / float(lag)
        if f0_min <= f0 <= f0_max:
            voiced.append(f0)

    if not voiced:
        return np.zeros(3, dtype=np.float32)
    f0s = np.asarray(voiced, dtype=np.float32)
    return np.asarray(
        [
            float(np.mean(f0s)) / 300.0,
            float(np.std(f0s)) / 100.0,
            float(len(voiced) / max(1, total)),
        ],
        dtype=np.float32,
    )


def _spectral_shape(arr: np.ndarray, *, sr: int, n_fft: int) -> np.ndarray:
    """Mean spectral centroid / bandwidth (normalized)."""
    n = min(arr.size, sr)  # up to 1s
    chunk = arr[:n]
    if chunk.size < 64:
        return np.zeros(2, dtype=np.float32)
    window = np.hanning(chunk.size).astype(np.float32)
    mag = np.abs(np.fft.rfft(chunk * window, n=n_fft)).astype(np.float32) + 1e-12
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr).astype(np.float32)
    total = float(np.sum(mag))
    centroid = float(np.sum(freqs * mag) / total)
    bandwidth = float(np.sqrt(np.sum(((freqs - centroid) ** 2) * mag) / total))
    nyq = float(sr) / 2.0
    return np.asarray([centroid / nyq, bandwidth / nyq], dtype=np.float32)


def mfcc_embed(audio: np.ndarray, *, sr: int | None = None) -> np.ndarray:
    """Timbre vector: CMVN MFCC (no c0) + F0 + spectral shape."""
    sr = sr or sample_rate()
    arr = _to_float_mono(audio)
    if arr.size < sr // 10:  # <100ms
        return np.zeros(_EMBED_DIM, dtype=np.float32)
    # Pre-emphasis
    arr = np.append(arr[0], arr[1:] - 0.97 * arr[:-1]).astype(np.float32)
    frame_len = int(0.025 * sr)
    hop = int(0.010 * sr)
    if arr.size < frame_len:
        return np.zeros(_EMBED_DIM, dtype=np.float32)
    n_fft = 1
    while n_fft < frame_len:
        n_fft *= 2
    window = np.hamming(frame_len).astype(np.float32)
    fb = _mel_filterbank(sr, n_fft, _N_MELS)
    mfccs: list[np.ndarray] = []
    for start in range(0, arr.size - frame_len + 1, hop):
        frame = arr[start : start + frame_len] * window
        spec = np.abs(np.fft.rfft(frame, n=n_fft)) ** 2
        mel = np.dot(fb, spec.astype(np.float32)) + 1e-10
        log_mel = np.log(mel).astype(np.float32)
        # Drop c0 (energy) — it collapses same-mic speakers after L2.
        mfccs.append(_dct_ii(log_mel, _N_MFCC)[1:])
    if not mfccs:
        return np.zeros(_EMBED_DIM, dtype=np.float32)
    mat = np.stack(mfccs, axis=0)
    # Do NOT apply utterance CMVN before pooling: it zeros mean/std and
    # removes the speaker cue. Dropping c0 already strips dominant energy.
    mean = mat.mean(axis=0)
    std = mat.std(axis=0)
    f0 = _f0_features(arr, sr=sr, frame_len=frame_len, hop=hop)
    shape = _spectral_shape(arr, sr=sr, n_fft=n_fft)
    vec = np.concatenate([mean, std, f0, shape]).astype(np.float32)
    if vec.size != _EMBED_DIM:
        # Defensive pad/trim
        out = np.zeros(_EMBED_DIM, dtype=np.float32)
        n = min(_EMBED_DIM, vec.size)
        out[:n] = vec[:n]
        vec = out
    norm = float(np.linalg.norm(vec)) + 1e-12
    return (vec / norm).astype(np.float32)


def _onnx_model_path() -> Path | None:
    raw = (config.LISTEN_SPEAKER_ONNX or "").strip()
    if raw:
        p = Path(raw)
        return p if p.is_file() else None
    default = Path(config.LISTEN_MODELS_DIR) / "speaker_embed.onnx"
    return default if default.is_file() else None


@lru_cache(maxsize=1)
def _onnx_session():  # type: ignore[no-untyped-def]
    path = _onnx_model_path()
    if path is None:
        return None
    try:
        import onnxruntime as ort  # type: ignore

        sess = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
        logger.info("listen speaker embed: ONNX %s", path)
        return sess
    except Exception as exc:  # noqa: BLE001
        logger.info("listen speaker ONNX unavailable (%s); using MFCC", exc)
        return None


def _onnx_embed(audio: np.ndarray, *, sr: int) -> np.ndarray | None:
    sess = _onnx_session()
    if sess is None:
        return None
    arr = _to_float_mono(audio)
    try:
        inp = sess.get_inputs()[0]
        name = inp.name
        # Most speaker ONNX expect [1, T] float32 at 16k.
        x = arr.astype(np.float32).reshape(1, -1)
        out = sess.run(None, {name: x})[0]
        vec = np.asarray(out, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(vec)) + 1e-12
        return (vec / norm).astype(np.float32)
    except Exception as exc:  # noqa: BLE001
        logger.debug("speaker ONNX embed failed: %s", exc)
        return None


def embed_pcm(audio: np.ndarray, *, sr: int | None = None) -> np.ndarray:
    """Return L2-normalized embedding for a PCM utterance."""
    sr = sr or sample_rate()
    onnx_vec = _onnx_embed(audio, sr=sr)
    if onnx_vec is not None and onnx_vec.size > 0:
        return onnx_vec
    return mfcc_embed(audio, sr=sr)
