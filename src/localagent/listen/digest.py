"""Daily voice-note digest → markdown (+ optional Cold ingest)."""

from __future__ import annotations

import logging
from pathlib import Path

from localagent import config
from localagent.listen.store import daily_path, format_notes_text, load_notes
from localagent.listen.types import local_date_str

logger = logging.getLogger(__name__)


def _heuristic_digest(day: str, notes_text: str) -> str:
    lines = [ln for ln in notes_text.splitlines() if ln.strip()]
    env_lines: list[str] = []
    play_lines: list[str] = []
    other_lines: list[str] = []
    for ln in lines:
        low = ln.lower()
        if "/playback/" in low or "/playback)" in low or "playback/" in low:
            play_lines.append(ln)
        elif "/environment/" in low or "/environment)" in low or "environment/" in low:
            env_lines.append(ln)
        else:
            other_lines.append(ln)
    bullets = []
    for ln in (env_lines + play_lines + other_lines)[:8]:
        body = ln.split(")", 1)[-1].strip() if ")" in ln else ln.lstrip("- ").strip()
        if body:
            bullets.append(f"- {body[:160]}")
    if not bullets:
        bullets = ["- （当日无有效语音摘录）"]

    def _section(title: str, items: list[str]) -> str:
        if not items:
            return f"## {title}\n\n_无_\n"
        return f"## {title}\n\n" + "\n".join(items[:12]) + "\n"

    return (
        f"# 语音日记 · {day}\n\n"
        f"## 摘要\n\n"
        + "\n".join(bullets)
        + "\n\n"
        + _section("现场对话", env_lines)
        + "\n"
        + _section("播放内容", play_lines)
        + "\n## 时间线摘录\n\n"
        + (notes_text or "_无记录_")
        + "\n"
    )


def _llm_digest(day: str, notes_text: str) -> str | None:
    try:
        from localagent.models.router import get_model_router
    except Exception:  # noqa: BLE001
        return None
    prompt = (
        f"将以下语音转写笔记整理成 {day} 的中文日记 Markdown。\n"
        "每条笔记标签形如 (mic|system_audio/ambient|wake/environment|playback/spk_xx)。\n"
        "必须区分「现场/环境人声」(origin=environment) 与「视频/音频播放」"
        "(origin=playback，含扬声器串音)；同一 speaker 标签尽量归为同一说话人。\n"
        "结构必须包含：## 摘要（3-8条要点）、## 现场对话、## 播放内容、"
        "## 时间线（按条目归纳）、## 待办/人名（若有，否则写无）、"
        "## 原始摘录（保留要点，可压缩）。\n"
        "只输出 Markdown，不要前言。\n\n"
        f"笔记：\n{notes_text}"
    )
    try:
        from localagent.models.router import ChatMessage

        router = get_model_router()
        text = router.chat(
            [ChatMessage(role="user", content=prompt)],
            temperature=0.2,
            usage_command="listen_digest",
        )
        text = (text or "").strip()
        if text.startswith("#"):
            return text
        return f"# 语音日记 · {day}\n\n{text}"
    except Exception as exc:  # noqa: BLE001
        logger.info("listen digest LLM failed: %s", exc)
        return None


def build_daily_digest(
    day: str | None = None,
    *,
    use_llm: bool = True,
    ingest: bool | None = None,
) -> Path:
    day = day or local_date_str()
    notes = load_notes(day, limit=1000)
    notes_text = format_notes_text(notes, max_chars=12000)
    if use_llm and notes:
        body = _llm_digest(day, notes_text) or _heuristic_digest(day, notes_text)
    else:
        body = _heuristic_digest(day, notes_text)

    path = daily_path(day)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")

    do_ingest = config.LISTEN_DIGEST_INGEST if ingest is None else ingest
    if do_ingest and notes:
        try:
            from localagent.ingest.add_file import add_file

            add_file(path)
            logger.info("listen digest ingested: %s", path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("listen digest ingest failed: %s", exc)
    return path
