"""Post-ASR quality gates — drop Whisper-style hallucinations / junk."""

from __future__ import annotations

import re

# Classic Whisper garbage on silence / noise
_JUNK_PATTERNS = (
    re.compile(r"(?:\d+\s*[xX×]\s*){3,}"),
    re.compile(r"(?:\d+\.\d+\s*[xX×]\s*){2,}"),
    re.compile(r"^(?:[.\s]|字幕|subtitles?|thanks for watching)+$", re.I),
    re.compile(r"(.)\1{8,}"),  # aaaaaaaaa
    re.compile(r"^(?:嗯+|啊+|呃+|oh+|uh+|um+)[.。…]*$", re.I),
)

_REPEAT_TOKEN = re.compile(r"(.{2,12})\1{3,}")


def is_junk_transcript(
    text: str,
    *,
    lang: str = "",
    no_speech_prob: float | None = None,
    no_speech_threshold: float = 0.6,
) -> bool:
    """Return True when the transcript should not be stored."""
    raw = (text or "").strip()
    if not raw:
        return True
    if no_speech_prob is not None and no_speech_prob >= no_speech_threshold:
        return True
    lang_l = (lang or "").strip().lower()
    if lang_l in {"nn", "no", "unknown"}:
        # Whisper "nn" + garbage is almost always hallucination
        if not re.search(r"[\u4e00-\u9fffA-Za-z]{2,}", raw):
            return True
    compact = re.sub(r"\s+", "", raw)
    if len(compact) < 2:
        return True
    # Mostly digits / punctuation / x multipliers
    alnum_cjk = re.sub(r"[^\w\u4e00-\u9fff]", "", compact, flags=re.UNICODE)
    if alnum_cjk and len(re.sub(r"[\dXx×\.]", "", alnum_cjk)) / max(len(alnum_cjk), 1) < 0.25:
        return True
    for pat in _JUNK_PATTERNS:
        if pat.search(raw):
            return True
    if _REPEAT_TOKEN.search(compact):
        return True
    return False


def resolve_asr_language(raw: str | None) -> str | None:
    """Normalize LA_LISTEN_ASR_LANGUAGE to backend-specific hints."""
    lang = (raw or "").strip()
    if not lang or lang.lower() in {"auto", "none", "detect"}:
        return None
    return lang


def language_for_qwen(lang: str | None) -> str | None:
    if not lang:
        return None
    key = lang.lower()
    mapping = {
        "zh": "Chinese",
        "zh-cn": "Chinese",
        "cn": "Chinese",
        "chinese": "Chinese",
        "en": "English",
        "english": "English",
        "ja": "Japanese",
        "japanese": "Japanese",
        "ko": "Korean",
        "korean": "Korean",
    }
    return mapping.get(key, lang)


def language_for_whisper(lang: str | None) -> str | None:
    if not lang:
        return None
    key = lang.lower()
    mapping = {
        "chinese": "zh",
        "zh-cn": "zh",
        "cn": "zh",
        "english": "en",
        "japanese": "ja",
        "korean": "ko",
    }
    return mapping.get(key, key if len(key) <= 3 else None)
