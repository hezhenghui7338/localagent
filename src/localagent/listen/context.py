"""Prefetch helpers so chat can answer「今天听到了什么」."""

from __future__ import annotations

from localagent.listen.store import daily_path, format_notes_text, load_notes
from localagent.listen.types import VoiceNote, local_date_str


def _origin_of(note: VoiceNote) -> str:
    return str((note.data or {}).get("origin") or "").strip() or "unknown"


def format_notes_by_origin(notes: list[VoiceNote], *, max_chars: int = 2500) -> str:
    """Group notes into environment / playback / other for prefetch."""
    if not notes:
        return ""
    buckets: dict[str, list[VoiceNote]] = {
        "environment": [],
        "playback": [],
        "other": [],
    }
    for n in notes:
        origin = _origin_of(n)
        if origin == "environment":
            buckets["environment"].append(n)
        elif origin == "playback":
            buckets["playback"].append(n)
        else:
            buckets["other"].append(n)

    parts: list[str] = []
    labels = (
        ("environment", "现场/环境人声"),
        ("playback", "视频/音频播放"),
        ("other", "未分类"),
    )
    budget = max_chars
    for key, title in labels:
        group = buckets[key]
        if not group:
            continue
        chunk = format_notes_text(group, max_chars=max(400, budget // 2))
        if not chunk:
            continue
        block = f"### {title}\n{chunk}"
        parts.append(block)
        budget -= len(block)
        if budget <= 200:
            break
    return "\n\n".join(parts).strip()


def format_listen_prefetch(*, day: str | None = None, limit: int = 40) -> str:
    day = day or local_date_str()
    notes = load_notes(day, limit=limit)
    parts: list[str] = []
    digest = daily_path(day)
    if digest.is_file():
        try:
            md = digest.read_text(encoding="utf-8").strip()
            if md:
                # Prefer summary section if present
                if "## 摘要" in md:
                    chunk = md.split("## 摘要", 1)[1]
                    chunk = chunk.split("##", 1)[0].strip()
                    parts.append(f"[listen daily {day} 摘要]\n{chunk}")
                else:
                    parts.append(f"[listen daily {day}]\n{md[:1200]}")
        except OSError:
            pass
    notes_text = format_notes_by_origin(notes, max_chars=2500)
    if not notes_text:
        notes_text = format_notes_text(notes, max_chars=2500)
    if notes_text:
        parts.append(f"[listen notes {day}]\n{notes_text}")
    return "\n\n".join(parts).strip()
