"""Voice notes JSONL store and daily markdown helpers."""

from __future__ import annotations

import json
from pathlib import Path

from localagent import config
from localagent.listen.types import VoiceNote, local_date_str, utc_now

_LIVE_MAX_BYTES_DEFAULT = 2 * 1024 * 1024


def notes_path(day: str | None = None) -> Path:
    config.ensure_data_dirs()
    return Path(config.LISTEN_NOTES_DIR) / f"{day or local_date_str()}.jsonl"


def daily_path(day: str | None = None) -> Path:
    config.ensure_data_dirs()
    return Path(config.LISTEN_DAILY_DIR) / f"{day or local_date_str()}.md"


def live_path() -> Path:
    config.ensure_data_dirs()
    return Path(config.LISTEN_LIVE_FILE)


def append_note(note: VoiceNote) -> Path:
    """Append one voice note; return the jsonl path."""
    if not note.ts:
        note.ts = utc_now()
    day = local_date_str(note.ts)
    path = notes_path(day)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(note.to_dict(), ensure_ascii=False) + "\n")
    return path


def _rotate_live_if_needed(path: Path) -> None:
    max_bytes = int(getattr(config, "LISTEN_LIVE_MAX_BYTES", _LIVE_MAX_BYTES_DEFAULT) or _LIVE_MAX_BYTES_DEFAULT)
    try:
        if not path.exists() or path.stat().st_size < max_bytes:
            return
    except OSError:
        return
    bak = path.with_suffix(path.suffix + ".1")
    try:
        if bak.exists():
            bak.unlink()
        path.replace(bak)
    except OSError:
        try:
            path.write_text("", encoding="utf-8")
        except OSError:
            pass


def append_live(note: VoiceNote) -> Path:
    """Append one line to the live transcript stream (for `la listen live`)."""
    if not note.ts:
        note.ts = utc_now()
    path = live_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _rotate_live_if_needed(path)
    data = dict(note.data or {})
    payload = {
        "ts": note.ts,
        "source": note.source,
        "mode": note.mode,
        "text": note.text,
        "data": {
            k: data[k]
            for k in (
                "origin",
                "origin_reason",
                "origin_confidence",
                "speaker_id",
                "speaker_label",
                "speaker_score",
            )
            if k in data
        },
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return path


def load_live(
    *,
    source: str | None = None,
    limit: int = 50,
) -> list[VoiceNote]:
    path = live_path()
    if not path.exists():
        return []
    out: list[VoiceNote] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(raw, dict):
            continue
        note = VoiceNote.from_dict(raw)
        if source and note.source != source:
            continue
        if note.text:
            out.append(note)
    if limit > 0:
        return out[-limit:]
    return out


def _note_tag(note: VoiceNote) -> str:
    data = note.data or {}
    origin = str(data.get("origin") or "").strip()
    speaker = str(data.get("speaker_label") or data.get("speaker_id") or "").strip()
    parts = [note.source, note.mode]
    if origin:
        parts.append(origin)
    if speaker:
        parts.append(speaker)
    return "/".join(parts)


def format_live_line(note: VoiceNote) -> str:
    ts = (note.ts or "")[11:19] or (note.ts or "")[:19]
    return f"[{ts}] {_note_tag(note)}  {note.text}"


def load_notes(
    day: str | None = None,
    *,
    source: str | None = None,
    limit: int = 500,
) -> list[VoiceNote]:
    path = notes_path(day)
    if not path.exists():
        return []
    out: list[VoiceNote] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(raw, dict):
            continue
        note = VoiceNote.from_dict(raw)
        if source and note.source != source:
            continue
        if note.text:
            out.append(note)
    if limit > 0:
        return out[-limit:]
    return out


def format_notes_text(
    notes: list[VoiceNote],
    *,
    max_chars: int = 4000,
) -> str:
    if not notes:
        return ""
    lines: list[str] = []
    for n in notes:
        ts = (n.ts or "")[11:19] or n.ts
        lines.append(f"- [{ts}] ({_note_tag(n)}) {n.text}")
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[-max_chars:]
        cut = text.find("\n")
        if cut > 0:
            text = text[cut + 1 :]
        text = "…\n" + text
    return text
