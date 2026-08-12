"""Voice activity detection — energy VAD with optional Silero ONNX."""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

from localagent import config
from localagent.listen.audio_util import int16_to_float32, rms_energy, sample_rate

logger = logging.getLogger(__name__)


@dataclass
class VADResult:
    speech: bool
    score: float


class EnergyVAD:
    """Lightweight RMS energy VAD (no extra deps)."""

    def __init__(self, threshold: float | None = None) -> None:
        self.threshold = float(
            threshold if threshold is not None else config.LISTEN_VAD_THRESHOLD
        )

    def __call__(self, audio: np.ndarray) -> VADResult:
        score = rms_energy(audio)
        return VADResult(speech=score >= self.threshold, score=score)


class SileroVAD:
    """Optional Silero VAD via onnxruntime if a model file is present."""

    def __init__(self, model_path: str | None = None) -> None:
        import onnxruntime as ort  # type: ignore

        from pathlib import Path

        path = Path(model_path or (config.LISTEN_MODELS_DIR / "silero_vad.onnx"))
        if not path.is_file():
            raise FileNotFoundError(f"silero vad model missing: {path}")
        self._session = ort.InferenceSession(
            str(path), providers=["CPUExecutionProvider"]
        )
        self._sr = sample_rate()
        self._state = None
        self._threshold = 0.5

    def __call__(self, audio: np.ndarray) -> VADResult:
        arr = np.asarray(audio, dtype=np.float32).reshape(-1)
        if np.max(np.abs(arr)) > 1.5:
            arr = int16_to_float32(arr.astype(np.int16))
        # Silero expects 512 samples @ 16kHz chunks typically; pad/truncate.
        need = 512 if self._sr == 16000 else 256
        if arr.size < need:
            arr = np.pad(arr, (0, need - arr.size))
        elif arr.size > need:
            arr = arr[:need]
        inputs = {"input": arr.reshape(1, -1)}
        # Different exports vary; fall back to energy on failure.
        try:
            out = self._session.run(None, inputs)
            score = float(np.asarray(out[0]).reshape(-1)[0])
        except Exception as exc:  # noqa: BLE001
            logger.debug("silero vad failed: %s", exc)
            score = rms_energy(arr)
            return VADResult(speech=score >= config.LISTEN_VAD_THRESHOLD, score=score)
        return VADResult(speech=score >= self._threshold, score=score)


def build_vad() -> EnergyVAD | SileroVAD:
    try:
        return SileroVAD()
    except Exception:  # noqa: BLE001
        return EnergyVAD()
