"""Shared types for the listen subsystem."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

ALL_SOURCES = ("mic", "system_audio")
IMPLEMENTED_SOURCES = frozenset(ALL_SOURCES)
SENSITIVE_SOURCES = frozenset(ALL_SOURCES)

SourceName = Literal["mic", "system_audio"]
NoteMode = Literal["ambient", "wake"]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def local_date_str(ts: str | None = None) -> str:
    """YYYY-MM-DD in local timezone."""
    if ts:
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            return dt.astimezone().date().isoformat()
        except ValueError:
            pass
    return datetime.now().astimezone().date().isoformat()


@dataclass
class VoiceNote:
    ts: str
    source: str
    mode: str
    text: str
    lang: str = ""
    duration_sec: float = 0.0
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> VoiceNote:
        return cls(
            ts=str(raw.get("ts") or utc_now()),
            source=str(raw.get("source") or "mic"),
            mode=str(raw.get("mode") or "ambient"),
            text=str(raw.get("text") or "").strip(),
            lang=str(raw.get("lang") or ""),
            duration_sec=float(raw.get("duration_sec") or 0.0),
            data=dict(raw.get("data") or {}),
        )
