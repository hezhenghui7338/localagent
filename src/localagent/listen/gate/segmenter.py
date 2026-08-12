"""Utterance segmenter driven by VAD frames."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from localagent import config
from localagent.listen.audio_util import sample_rate


@dataclass
class Segment:
    pcm: np.ndarray
    duration_sec: float
    speech_sec: float


@dataclass
class UtteranceSegmenter:
    """Accumulate speech frames; emit a segment on trailing silence or max length."""

    min_speech_sec: float = field(default_factory=lambda: float(config.LISTEN_MIN_SPEECH_SEC))
    max_utterance_sec: float = field(
        default_factory=lambda: float(config.LISTEN_MAX_UTTERANCE_SEC)
    )
    silence_end_sec: float = field(
        default_factory=lambda: float(config.LISTEN_SILENCE_END_SEC)
    )
    _buf: list[np.ndarray] = field(default_factory=list, init=False, repr=False)
    _speech_frames: int = field(default=0, init=False)
    _silence_frames: int = field(default=0, init=False)
    _in_speech: bool = field(default=False, init=False)
    _frame_sec: float = field(default=0.0, init=False)

    def reset(self) -> None:
        self._buf.clear()
        self._speech_frames = 0
        self._silence_frames = 0
        self._in_speech = False
        self._frame_sec = 0.0

    def push(self, frame: np.ndarray, *, speech: bool) -> Segment | None:
        """Push one audio frame. Return a completed Segment or None."""
        arr = np.asarray(frame).reshape(-1)
        if arr.size == 0:
            return None
        frame_sec = arr.size / float(sample_rate())
        self._frame_sec = frame_sec

        if speech:
            self._in_speech = True
            self._silence_frames = 0
            self._speech_frames += 1
            self._buf.append(arr.copy())
        elif self._in_speech:
            self._silence_frames += 1
            self._buf.append(arr.copy())
        else:
            return None

        speech_sec = self._speech_frames * frame_sec
        total_sec = len(self._buf) * frame_sec
        silence_sec = self._silence_frames * frame_sec

        if total_sec >= self.max_utterance_sec:
            return self._emit()
        if (
            self._in_speech
            and speech_sec >= self.min_speech_sec
            and silence_sec >= self.silence_end_sec
        ):
            return self._emit()
        return None

    def flush(self) -> Segment | None:
        speech_sec = self._speech_frames * (self._frame_sec or 0.03)
        if self._buf and speech_sec >= self.min_speech_sec:
            return self._emit()
        self.reset()
        return None

    def _emit(self) -> Segment | None:
        if not self._buf:
            self.reset()
            return None
        pcm = np.concatenate(self._buf)
        duration = pcm.size / float(sample_rate())
        speech_sec = self._speech_frames * (self._frame_sec or 0.03)
        self.reset()
        if speech_sec < self.min_speech_sec:
            return None
        return Segment(pcm=pcm, duration_sec=duration, speech_sec=speech_sec)
