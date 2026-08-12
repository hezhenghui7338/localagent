"""Heuristic speech vs music/noise classifier for system-audio gating."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np

from localagent.listen.audio_util import (
    rms_energy,
    spectral_flatness,
    zero_crossing_rate,
)

Kind = Literal["speech", "music", "noise", "silence"]


@dataclass
class KindResult:
    kind: Kind
    score: float
    reason: str


def classify_audio(audio: np.ndarray) -> KindResult:
    """Cheap heuristics: skip music-like / silence before ASR on system track."""
    energy = rms_energy(audio)
    if energy < 0.008:
        return KindResult("silence", energy, "low_energy")
    flat = spectral_flatness(audio)
    zcr = zero_crossing_rate(audio)
    # Music often has steadier energy + mid flatness; speech has more ZCR variation.
    # These are intentionally conservative: prefer false "speech" over dropping dialogue.
    if energy > 0.04 and 0.15 < flat < 0.55 and zcr < 0.08:
        return KindResult("music", flat, "steady_tonal")
    if energy < 0.015 and zcr > 0.25:
        return KindResult("noise", zcr, "noisy_zcr")
    return KindResult("speech", energy, "default_speech")
