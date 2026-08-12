"""CLI handlers for `la listen …`."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

from localagent import config
from localagent.audit.events import log_event
from localagent.i18n import t
from localagent.listen.digest import build_daily_digest
from localagent.listen.profile import (
    grant_source,
    load_profile,
    save_profile,
    ungrant_source,
)
from localagent.listen.schedule import disable_daemon, enable_daemon, schedule_status
from localagent.listen.store import (
    format_live_line,
    format_notes_text,
    live_path,
    load_live,
    load_notes,
)
from localagent.listen.types import (
    ALL_SOURCES,
    IMPLEMENTED_SOURCES,
    SENSITIVE_SOURCES,
    VoiceNote,
    local_date_str,
)


def cmd_listen(args: argparse.Namespace) -> int:
    action = getattr(args, "listen_action", None) or getattr(args, "action", None)
    if not action:
        return _cmd_status(args)
    handlers = {
        "status": _cmd_status,
        "grant": _cmd_grant,
        "ungrant": _cmd_ungrant,
        "daemon": _cmd_daemon,
        "notes": _cmd_notes,
        "live": _cmd_live,
        "digest": _cmd_digest,
        "pause": _cmd_pause,
        "resume": _cmd_resume,
        "wake": _cmd_wake,
        "speakers": _cmd_speakers,
        "speaker": _cmd_speaker,
    }
    fn = handlers.get(action)
    if not fn:
        print(t("listen.cmd_unknown", action=action))
        return 1
    return fn(args)


def _expand_sources(raw: list[str]) -> list[str]:
    out: list[str] = []
    for item in raw:
        if item == "all":
            out.extend(sorted(IMPLEMENTED_SOURCES))
        else:
            out.append(item)
    # dedupe preserve order
    seen: set[str] = set()
    uniq: list[str] = []
    for s in out:
        if s not in seen:
            seen.add(s)
            uniq.append(s)
    return uniq


def _cmd_status(args: argparse.Namespace) -> int:
    profile = load_profile()
    sched = schedule_status()
    print(t("listen.status_header"))
    for src in ALL_SOURCES:
        g = profile.grant_for(src)
        mark = "✓" if g.granted else "·"
        when = f" @ {g.granted_at}" if g.granted and g.granted_at else ""
        print(f"  {mark} {src}{when}")
    print(
        t(
            "listen.status_flags",
            wake="on" if profile.wake_enabled else "off",
            ambient="on" if profile.ambient_enabled else "off",
            paused="yes" if profile.paused else "no",
        )
    )
    print(
        t(
            "listen.status_daemon",
            enabled="yes" if sched.enabled or profile.daemon_enabled else "no",
            backend=sched.backend,
            detail=sched.detail,
        )
    )
    day = local_date_str()
    n = len(load_notes(day, limit=10000))
    print(t("listen.status_notes_today", day=day, n=n))
    try:
        from localagent.listen.asr import asr_status_summary

        print(t("listen.status_asr", summary=asr_status_summary()))
    except Exception:  # noqa: BLE001
        pass
    mic_ok = profile.is_granted("mic")
    sys_ok = profile.is_granted("system_audio")
    if mic_ok and sys_ok:
        print(t("listen.status_origin_dual"))
    elif mic_ok and not sys_ok:
        print(t("listen.status_origin_mic_only"))
    print(t("listen.status_hint"))
    return 0


def _cmd_grant(args: argparse.Namespace) -> int:
    sources = _expand_sources(list(getattr(args, "sources", []) or []))
    if not sources:
        print(t("listen.grant_usage"))
        return 1
    yes = bool(getattr(args, "yes", False))
    for source in sources:
        if source not in IMPLEMENTED_SOURCES:
            print(t("listen.grant_unknown", source=source))
            return 1
        access = _describe_access(source)
        print(t("listen.grant_access", source=source))
        for line in access:
            print(f"  · {line}")
        if source in SENSITIVE_SOURCES and not yes:
            ans = input(t("listen.grant_confirm", source=source)).strip().lower()
            if ans not in ("y", "yes", "是"):
                print(t("listen.grant_aborted", source=source))
                continue
        grant_source(source)
        log_event("listen.grant", source=source, summary=f"granted {source}")
        print(t("listen.grant_ok", source=source))
    profile = load_profile()
    if profile.is_granted("mic") and not profile.is_granted("system_audio"):
        print(t("listen.grant_dual_hint"))
    print(t("listen.grant_next"))
    return 0


def _describe_access(source: str) -> list[str]:
    if source == "mic":
        from localagent.listen.capture.mic import describe_access

        return describe_access()
    if source == "system_audio":
        from localagent.listen.capture.system_audio import describe_access

        return describe_access()
    return []


def _cmd_ungrant(args: argparse.Namespace) -> int:
    sources = list(getattr(args, "sources", []) or [])
    if not sources:
        print(t("listen.ungrant_usage"))
        return 1
    for source in sources:
        ungrant_source(source)
        log_event("listen.ungrant", source=source, summary=f"ungranted {source}")
        print(t("listen.ungrant_ok", source=source))
    return 0


def _cmd_daemon(args: argparse.Namespace) -> int:
    sub = getattr(args, "daemon_action", None) or "status"
    if sub == "run":
        from localagent.listen.daemon import run_daemon

        return run_daemon()
    if sub == "start":
        try:
            st = enable_daemon()
        except RuntimeError as exc:
            print(f"[listen] {exc}")
            return 1
        print(t("listen.daemon_started", backend=st.backend, detail=st.detail))
        print(t("listen.daemon_start_hint"))
        return 0
    if sub == "stop":
        st = disable_daemon()
        print(t("listen.daemon_stopped", detail=st.detail))
        return 0
    # status
    st = schedule_status()
    profile = load_profile()
    print(
        t(
            "listen.daemon_status",
            enabled="yes" if st.enabled or profile.daemon_enabled else "no",
            backend=st.backend,
            detail=st.detail,
        )
    )
    pid_file = Path(__import__("localagent.config", fromlist=["LISTEN_DAEMON_PID_FILE"]).LISTEN_DAEMON_PID_FILE)
    if pid_file.exists():
        print(t("listen.daemon_pid", pid=pid_file.read_text(encoding="utf-8").strip()))
    return 0


def _cmd_notes(args: argparse.Namespace) -> int:
    day = getattr(args, "date", None) or local_date_str()
    if day in ("today", "今日"):
        day = local_date_str()
    source = getattr(args, "source", None) or None
    notes = load_notes(day, source=source, limit=int(getattr(args, "limit", 200) or 200))
    if not notes:
        print(t("listen.notes_empty", day=day))
        return 0
    print(t("listen.notes_header", day=day, n=len(notes)))
    print(format_notes_text(notes, max_chars=20000))
    return 0


def _daemon_pid_alive() -> int | None:
    pid_file = Path(config.LISTEN_DAEMON_PID_FILE)
    if not pid_file.exists():
        return None
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    if pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    return pid


def _parse_live_line(raw_line: str, *, source: str | None) -> VoiceNote | None:
    line = raw_line.strip()
    if not line:
        return None
    try:
        raw = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, dict):
        return None
    note = VoiceNote.from_dict(raw)
    if source and note.source != source:
        return None
    if not note.text:
        return None
    return note


def read_live_follow_chunk(path: Path, offset: int) -> tuple[bytes, int]:
    """Read new bytes from live.jsonl using binary offsets (safe for UTF-8)."""
    with path.open("rb") as fh:
        fh.seek(offset)
        chunk = fh.read()
        return chunk, fh.tell()


def _cmd_live(args: argparse.Namespace) -> int:
    """Show recent ASR transcripts; optionally follow live.jsonl like tail -f."""
    source = getattr(args, "source", None) or None
    limit = int(getattr(args, "limit", 20) or 20)
    follow = not bool(getattr(args, "no_follow", False))
    path = live_path()
    pid = _daemon_pid_alive()
    if pid is None:
        print(t("listen.live_daemon_hint"))
    else:
        print(t("listen.live_header", pid=pid, path=str(path)))

    history = load_live(source=source, limit=limit)
    if history:
        print(t("listen.live_recent", n=len(history)))
        for note in history:
            print(format_live_line(note), flush=True)
    else:
        print(t("listen.live_empty"))

    if not follow:
        return 0

    print(t("listen.live_waiting"), flush=True)
    offset = 0
    try:
        if path.exists():
            offset = path.stat().st_size
    except OSError:
        offset = 0

    last_pid_check = 0.0
    warned_dead = pid is None
    try:
        while True:
            now = time.monotonic()
            if now - last_pid_check >= 5.0:
                last_pid_check = now
                if not warned_dead and _daemon_pid_alive() is None:
                    print(t("listen.live_daemon_gone"), flush=True)
                    warned_dead = True
            try:
                if not path.exists():
                    time.sleep(0.3)
                    continue
                size = path.stat().st_size
                if size < offset:
                    # rotated
                    offset = 0
                if size == offset:
                    time.sleep(0.3)
                    continue
                chunk, offset = read_live_follow_chunk(path, offset)
                text = chunk.decode("utf-8", errors="replace")
                for raw_line in text.splitlines():
                    note = _parse_live_line(raw_line, source=source)
                    if note is not None:
                        print(format_live_line(note), flush=True)
            except OSError:
                time.sleep(0.3)
    except KeyboardInterrupt:
        print()
        print(t("listen.live_stopped"))
        return 0


def _cmd_digest(args: argparse.Namespace) -> int:
    day = getattr(args, "date", None) or local_date_str()
    if day in ("today", "今日"):
        day = local_date_str()
    use_llm = not bool(getattr(args, "heuristic", False))
    ingest = bool(getattr(args, "ingest", False))
    path = build_daily_digest(day, use_llm=use_llm, ingest=ingest or None)
    print(t("listen.digest_ok", path=str(path)))
    return 0


def _cmd_pause(args: argparse.Namespace) -> int:
    profile = load_profile()
    profile.paused = True
    save_profile(profile)
    print(t("listen.paused"))
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    profile = load_profile()
    profile.paused = False
    save_profile(profile)
    print(t("listen.resumed"))
    return 0


def _cmd_wake(args: argparse.Namespace) -> int:
    sub = getattr(args, "wake_action", None) or "test"
    profile = load_profile()
    if sub == "threshold":
        val = float(getattr(args, "value", 0.5))
        profile.wake_threshold = val
        save_profile(profile)
        print(t("listen.wake_threshold_set", value=val))
        return 0
    # test: show engine + keywords
    from localagent.listen.gate.wakeword import AsrPreviewWakeEngine, build_wake_engine

    engine = build_wake_engine(threshold=profile.wake_threshold)
    kind = "openwakeword" if not isinstance(engine, AsrPreviewWakeEngine) else "asr_preview"
    print(t("listen.wake_test", kind=kind, keywords=", ".join(config.LISTEN_WAKE_KEYWORDS)))
    model = config.LISTEN_WAKE_MODEL or str(Path(config.LISTEN_MODELS_DIR) / "lala.onnx")
    print(t("listen.wake_model_hint", path=model))
    return 0


def _cmd_speakers(args: argparse.Namespace) -> int:
    from localagent.listen.speaker import load_registry, reset_registry

    action = getattr(args, "speakers_action", None) or "list"
    if action == "reset":
        reset_registry()
        print(t("listen.speakers_reset_ok", path=str(config.LISTEN_SPEAKERS_FILE)))
        print(t("listen.speakers_reset_hint"))
        return 0

    reg = load_registry()
    rows = reg.list_speakers()
    if not rows:
        print(t("listen.speakers_empty"))
        return 0
    print(t("listen.speakers_header", n=len(rows), path=str(config.LISTEN_SPEAKERS_FILE)))
    for rec in rows:
        label = rec.label or "-"
        print(
            t(
                "listen.speakers_row",
                id=rec.id,
                label=label,
                count=rec.count,
                updated=rec.updated_at or "-",
            )
        )
    print(t("listen.speakers_rename_hint"))
    return 0


def _cmd_speaker(args: argparse.Namespace) -> int:
    sub = getattr(args, "speaker_action", None) or "rename"
    if sub != "rename":
        print(t("listen.speaker_usage"))
        return 1
    speaker_id = str(getattr(args, "speaker_id", "") or "").strip()
    label = str(getattr(args, "label", "") or "").strip()
    if not speaker_id or not label:
        print(t("listen.speaker_usage"))
        return 1
    from localagent.listen.speaker import load_registry

    reg = load_registry()
    rec = reg.rename(speaker_id, label)
    if rec is None:
        print(t("listen.speaker_missing", id=speaker_id))
        return 1
    print(t("listen.speaker_renamed", id=rec.id, label=rec.label))
    return 0
