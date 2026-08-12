"""Persistent speaker centroids for timbre clustering."""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from localagent import config
from localagent.listen.speaker.embed import cosine_similarity, embed_pcm
from localagent.listen.types import utc_now

logger = logging.getLogger(__name__)


def speakers_path() -> Path:
    return Path(config.LISTEN_SPEAKERS_FILE)


@dataclass
class SpeakerRecord:
    id: str
    centroid: list[float]
    count: int = 0
    label: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "centroid": list(self.centroid),
            "count": int(self.count),
            "label": self.label,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> SpeakerRecord:
        return cls(
            id=str(raw.get("id") or ""),
            centroid=[float(x) for x in (raw.get("centroid") or [])],
            count=int(raw.get("count") or 0),
            label=str(raw.get("label") or ""),
            updated_at=str(raw.get("updated_at") or ""),
        )


@dataclass
class SpeakerAssign:
    speaker_id: str
    speaker_label: str
    score: float
    is_new: bool = False


@dataclass
class SpeakersRegistry:
    speakers: dict[str, SpeakerRecord] = field(default_factory=dict)
    next_index: int = 1
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "next_index": self.next_index,
            "speakers": {k: v.to_dict() for k, v in self.speakers.items()},
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> SpeakersRegistry:
        raw = raw or {}
        speakers_raw = dict(raw.get("speakers") or {})
        speakers = {
            sid: SpeakerRecord.from_dict(val if isinstance(val, dict) else {})
            for sid, val in speakers_raw.items()
            if sid
        }
        next_index = int(raw.get("next_index") or 1)
        if speakers:
            max_n = 0
            for sid in speakers:
                if sid.startswith("spk_"):
                    try:
                        max_n = max(max_n, int(sid.split("_", 1)[1]))
                    except ValueError:
                        pass
            next_index = max(next_index, max_n + 1)
        return cls(speakers=speakers, next_index=next_index)

    def save(self, path: Path | None = None) -> Path:
        path = path or speakers_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            payload = self.to_dict()
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
        return path

    def list_speakers(self) -> list[SpeakerRecord]:
        with self._lock:
            return sorted(self.speakers.values(), key=lambda s: s.id)

    def rename(self, speaker_id: str, label: str) -> SpeakerRecord | None:
        with self._lock:
            rec = self.speakers.get(speaker_id)
            if rec is None:
                return None
            rec.label = (label or "").strip()
            rec.updated_at = utc_now()
        self.save()
        return rec

    def display_name(self, speaker_id: str) -> str:
        with self._lock:
            rec = self.speakers.get(speaker_id)
            if rec is None:
                return speaker_id
            return rec.label or rec.id

    def assign_embedding(self, embedding: np.ndarray) -> SpeakerAssign:
        vec = np.asarray(embedding, dtype=np.float32).reshape(-1)
        if vec.size == 0 or float(np.linalg.norm(vec)) < 1e-8:
            return SpeakerAssign(speaker_id="", speaker_label="", score=0.0, is_new=False)

        threshold = float(config.LISTEN_SPEAKER_THRESHOLD)
        max_speakers = max(1, int(config.LISTEN_SPEAKER_MAX))

        with self._lock:
            best_id = ""
            best_score = -1.0
            for sid, rec in self.speakers.items():
                if not rec.centroid:
                    continue
                score = cosine_similarity(vec, np.asarray(rec.centroid, dtype=np.float32))
                if score > best_score:
                    best_score = score
                    best_id = sid

            if best_id and best_score >= threshold:
                rec = self.speakers[best_id]
                old = np.asarray(rec.centroid, dtype=np.float32)
                if old.size != vec.size:
                    # Dim mismatch (ONNX vs MFCC) — start fresh centroid.
                    rec.centroid = vec.tolist()
                    rec.count = 1
                else:
                    n = max(1, int(rec.count))
                    # Cap EMA so early mistakes cannot freeze the centroid forever.
                    alpha = min(0.25, 1.0 / float(n + 1))
                    merged = (1.0 - alpha) * old + alpha * vec
                    merged = merged / (float(np.linalg.norm(merged)) + 1e-12)
                    rec.centroid = merged.astype(np.float32).tolist()
                    rec.count = n + 1
                rec.updated_at = utc_now()
                label = rec.label or rec.id
                assign = SpeakerAssign(
                    speaker_id=rec.id,
                    speaker_label=label,
                    score=float(best_score),
                    is_new=False,
                )
            elif len(self.speakers) >= max_speakers and best_id:
                # Cap reached: force-attach to nearest.
                rec = self.speakers[best_id]
                rec.count = int(rec.count) + 1
                rec.updated_at = utc_now()
                assign = SpeakerAssign(
                    speaker_id=rec.id,
                    speaker_label=rec.label or rec.id,
                    score=float(best_score),
                    is_new=False,
                )
            else:
                sid = f"spk_{self.next_index:02d}"
                self.next_index += 1
                rec = SpeakerRecord(
                    id=sid,
                    centroid=vec.tolist(),
                    count=1,
                    label="",
                    updated_at=utc_now(),
                )
                self.speakers[sid] = rec
                assign = SpeakerAssign(
                    speaker_id=sid,
                    speaker_label=sid,
                    score=1.0,
                    is_new=True,
                )

        try:
            self.save()
        except OSError as exc:
            logger.warning("speakers save failed: %s", exc)
        return assign

    def assign_pcm(self, pcm: np.ndarray) -> SpeakerAssign:
        return self.assign_embedding(embed_pcm(pcm))

    def reset(self, path: Path | None = None) -> Path:
        """Clear all speaker centroids and rewrite speakers.json."""
        path = path or speakers_path()
        with self._lock:
            self.speakers.clear()
            self.next_index = 1
        return self.save(path)


def reset_registry(path: Path | None = None) -> SpeakersRegistry:
    """Empty speakers.json and return a fresh registry."""
    reg = SpeakersRegistry()
    reg.reset(path)
    return reg


def load_registry(path: Path | None = None) -> SpeakersRegistry:
    path = path or speakers_path()
    if not path.is_file():
        return SpeakersRegistry()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("speakers load failed: %s", exc)
        return SpeakersRegistry()
    if not isinstance(raw, dict):
        return SpeakersRegistry()
    return SpeakersRegistry.from_dict(raw)
