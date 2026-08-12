"""Wake-word detection for「lala」— openWakeWord ONNX or ASR-preview fallback."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from localagent import config
from localagent.listen.audio_util import sample_rate

logger = logging.getLogger(__name__)


@dataclass
class WakeHit:
    score: float
    keyword: str
    backend: str


class WakeWordEngine:
    """Unified wake-word interface."""

    def reset(self) -> None:
        return None

    def push(self, frame: np.ndarray) -> WakeHit | None:
        raise NotImplementedError


class OpenWakeWordEngine(WakeWordEngine):
    def __init__(self, model_path: Path, threshold: float = 0.5) -> None:
        from openwakeword.model import Model  # type: ignore

        self._threshold = threshold
        self._model = Model(wakeword_models=[str(model_path)])
        self._name = Path(model_path).stem

    def reset(self) -> None:
        try:
            self._model.reset()
        except Exception:  # noqa: BLE001
            pass

    def push(self, frame: np.ndarray) -> WakeHit | None:
        arr = np.asarray(frame, dtype=np.int16).reshape(-1)
        if arr.dtype != np.int16:
            from localagent.listen.audio_util import float32_to_int16

            arr = float32_to_int16(np.asarray(frame, dtype=np.float32))
        # openWakeWord expects 16-bit PCM chunks (often 1280 samples @ 16k)
        scores = self._model.predict(arr)
        best_name = ""
        best = 0.0
        for name, score in (scores or {}).items():
            val = float(score)
            if val > best:
                best = val
                best_name = str(name)
        if best >= self._threshold:
            return WakeHit(score=best, keyword=best_name or self._name, backend="openwakeword")
        return None


class AsrPreviewWakeEngine(WakeWordEngine):
    """Fallback: buffer ~1.2s after speech starts, ASR, match keywords.

    Used when no openWakeWord ONNX model is available. Higher latency/cost
    than a dedicated spotter, but works with the existing ASR stack.
    """

    def __init__(
        self,
        keywords: list[str] | None = None,
        *,
        preview_sec: float = 1.4,
        cooldown_sec: float | None = None,
        transcribe_fn=None,
    ) -> None:
        self.keywords = [k.lower() for k in (keywords or config.LISTEN_WAKE_KEYWORDS)]
        self.preview_sec = preview_sec
        self.cooldown_sec = float(
            cooldown_sec
            if cooldown_sec is not None
            else config.LISTEN_WAKE_COOLDOWN_SEC
        )
        self._transcribe_fn = transcribe_fn
        self._buf: list[np.ndarray] = []
        self._collecting = False
        self._last_hit = 0.0
        self._patterns = [
            re.compile(re.escape(k), re.IGNORECASE) for k in self.keywords if k
        ]

    def reset(self) -> None:
        self._buf.clear()
        self._collecting = False

    def begin_speech(self) -> None:
        if time.monotonic() - self._last_hit < self.cooldown_sec:
            return
        self._collecting = True
        self._buf.clear()

    def push(self, frame: np.ndarray) -> WakeHit | None:
        if not self._collecting:
            return None
        arr = np.asarray(frame).reshape(-1)
        self._buf.append(arr.copy())
        total = sum(x.size for x in self._buf) / float(sample_rate())
        if total < self.preview_sec:
            return None
        self._collecting = False
        pcm = np.concatenate(self._buf)
        self._buf.clear()
        try:
            fn = self._transcribe_fn
            if fn is None:
                from localagent.listen.asr import transcribe_pcm

                fn = transcribe_pcm
            result = fn(pcm)
            text = (result.text or "").strip().lower()
        except Exception as exc:  # noqa: BLE001
            logger.debug("wake ASR preview failed: %s", exc)
            return None
        for pat, kw in zip(self._patterns, self.keywords):
            if pat.search(text):
                self._last_hit = time.monotonic()
                return WakeHit(score=1.0, keyword=kw, backend="asr_preview")
        # Also accept wake at the start of longer phrases.
        compact = re.sub(r"[\s,，。！!？?]", "", text)
        for kw in self.keywords:
            needle = re.sub(r"\s+", "", kw.lower())
            if needle and compact.startswith(needle):
                self._last_hit = time.monotonic()
                return WakeHit(score=0.9, keyword=kw, backend="asr_preview")
        return None


def build_wake_engine(*, threshold: float = 0.5, transcribe_fn=None) -> WakeWordEngine:
    model = (config.LISTEN_WAKE_MODEL or "").strip()
    candidates = []
    if model:
        candidates.append(Path(model))
    candidates.append(Path(config.LISTEN_MODELS_DIR) / "lala.onnx")
    candidates.append(Path(config.LISTEN_MODELS_DIR) / "lala.tflite")
    for path in candidates:
        if path.is_file():
            try:
                return OpenWakeWordEngine(path, threshold=threshold)
            except Exception as exc:  # noqa: BLE001
                logger.warning("openWakeWord load failed (%s): %s", path, exc)
    logger.info(
        "listen wake: using ASR-preview fallback for keywords %s "
        "(place openWakeWord ONNX at %s to upgrade)",
        config.LISTEN_WAKE_KEYWORDS,
        Path(config.LISTEN_MODELS_DIR) / "lala.onnx",
    )
    return AsrPreviewWakeEngine(transcribe_fn=transcribe_fn)
