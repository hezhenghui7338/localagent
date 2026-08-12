"""Speaker embedding + persistent timbre clustering for listen notes."""

from __future__ import annotations

from localagent.listen.speaker.embed import embed_pcm, cosine_similarity
from localagent.listen.speaker.registry import (
    SpeakerAssign,
    SpeakerRecord,
    SpeakersRegistry,
    load_registry,
    reset_registry,
    speakers_path,
)

__all__ = [
    "SpeakerAssign",
    "SpeakerRecord",
    "SpeakersRegistry",
    "cosine_similarity",
    "embed_pcm",
    "load_registry",
    "reset_registry",
    "speakers_path",
]
