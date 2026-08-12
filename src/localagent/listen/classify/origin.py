"""Classify listen notes as environment speech vs media playback (dual-track)."""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Literal

from localagent import config

OriginName = Literal["environment", "playback"]


@dataclass
class OriginResult:
    origin: OriginName
    reason: str
    confidence: str = "high"  # high | low
    match_score: float = 0.0


@dataclass
class SystemUtterance:
    ts_mono: float
    text: str
    speaker_id: str = ""


_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^\w\u4e00-\u9fff]+", re.UNICODE)


def normalize_text(text: str) -> str:
    s = (text or "").strip().lower()
    s = _PUNCT_RE.sub("", s)
    s = _WS_RE.sub("", s)
    return s


def text_overlap_ratio(a: str, b: str) -> float:
    """Character bigram Jaccard; falls back to containment for short strings."""
    na, nb = normalize_text(a), normalize_text(b)
    if not na or not nb:
        return 0.0
    if na in nb or nb in na:
        shorter, longer = (na, nb) if len(na) <= len(nb) else (nb, na)
        return float(len(shorter) / max(1, len(longer)))
    if len(na) < 2 or len(nb) < 2:
        return 1.0 if na == nb else 0.0

    def bigrams(s: str) -> set[str]:
        return {s[i : i + 2] for i in range(len(s) - 1)}

    ba, bb = bigrams(na), bigrams(nb)
    inter = len(ba & bb)
    union = len(ba | bb) or 1
    return float(inter / union)


@dataclass
class SystemTranscriptBuffer:
    """Recent system_audio transcripts for mic bleed detection."""

    window_sec: float = 0.0
    maxlen: int = 40
    _items: Deque[SystemUtterance] = field(default_factory=deque)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        if self.window_sec <= 0:
            self.window_sec = float(config.LISTEN_ORIGIN_BLEED_WINDOW_SEC)
        self._items = deque(maxlen=self.maxlen)

    def add(self, text: str, *, speaker_id: str = "", ts_mono: float | None = None) -> None:
        text = (text or "").strip()
        if not text:
            return
        item = SystemUtterance(
            ts_mono=float(time.monotonic() if ts_mono is None else ts_mono),
            text=text,
            speaker_id=speaker_id or "",
        )
        with self._lock:
            self._items.append(item)
            self._prune_locked(item.ts_mono)

    def _prune_locked(self, now: float) -> None:
        cutoff = now - float(self.window_sec)
        while self._items and self._items[0].ts_mono < cutoff:
            self._items.popleft()

    def recent(self) -> list[SystemUtterance]:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            return list(self._items)

    def best_bleed_match(self, text: str) -> tuple[float, SystemUtterance | None]:
        best = 0.0
        best_item: SystemUtterance | None = None
        for item in self.recent():
            score = text_overlap_ratio(text, item.text)
            if score > best:
                best = score
                best_item = item
        return best, best_item


def classify_origin(
    *,
    source: str,
    text: str,
    system_granted: bool,
    buffer: SystemTranscriptBuffer | None = None,
    kind: str = "",
) -> OriginResult:
    """Dual-track origin: system speech → playback; mic↔system bleed → playback."""
    src = (source or "").strip()
    if src == "system_audio":
        if kind and kind != "speech":
            # Caller normally skips ASR for non-speech; still tag if reached.
            return OriginResult("playback", f"system_{kind}", confidence="high")
        return OriginResult("playback", "system_track", confidence="high")

    # mic (and any other source treated as room mic)
    if not system_granted:
        return OriginResult(
            "environment",
            "default_mic",
            confidence="low",
        )

    ratio_need = float(config.LISTEN_ORIGIN_BLEED_TEXT_RATIO)
    if buffer is not None:
        score, _hit = buffer.best_bleed_match(text)
        if score >= ratio_need:
            return OriginResult(
                "playback",
                "mic_bleed",
                confidence="high",
                match_score=score,
            )

    return OriginResult("environment", "default_mic", confidence="high")
