"""Unit tests for listen store / VAD segmenter / digest / queries."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from localagent.listen.classify.audio_kind import classify_audio
from localagent.listen.gate.segmenter import UtteranceSegmenter
from localagent.listen.gate.vad import EnergyVAD
from localagent.listen.gate.wakeword import AsrPreviewWakeEngine
from localagent.listen.store import (
    append_live,
    append_note,
    format_live_line,
    format_notes_text,
    load_live,
    load_notes,
)
from localagent.listen.types import VoiceNote, local_date_str, utc_now


@pytest.fixture()
def listen_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    notes = tmp_path / "notes"
    daily = tmp_path / "daily"
    ring = tmp_path / "ring"
    notes.mkdir()
    daily.mkdir()
    ring.mkdir()
    monkeypatch.setattr("localagent.config.LISTEN_DIR", tmp_path)
    monkeypatch.setattr("localagent.config.LISTEN_NOTES_DIR", notes)
    monkeypatch.setattr("localagent.config.LISTEN_DAILY_DIR", daily)
    monkeypatch.setattr("localagent.config.LISTEN_RING_DIR", ring)
    monkeypatch.setattr("localagent.config.LISTEN_PROFILE_FILE", tmp_path / "profile.json")
    monkeypatch.setattr("localagent.config.LISTEN_LIVE_FILE", tmp_path / "live.jsonl")
    monkeypatch.setattr("localagent.config.LISTEN_DAEMON_PID_FILE", tmp_path / "daemon.pid")
    monkeypatch.setattr("localagent.config.LISTEN_SPEAKERS_FILE", tmp_path / "speakers.json")
    monkeypatch.setattr("localagent.config.LISTEN_LIVE_MAX_BYTES", 2 * 1024 * 1024)
    return tmp_path


def test_append_and_load_notes(listen_dirs: Path) -> None:
    note = VoiceNote(
        ts=utc_now(),
        source="mic",
        mode="ambient",
        text="你好世界",
        duration_sec=2.0,
    )
    path = append_note(note)
    assert path.exists()
    notes = load_notes(local_date_str(note.ts))
    assert len(notes) == 1
    assert notes[0].text == "你好世界"
    text = format_notes_text(notes)
    assert "你好世界" in text


def test_energy_vad_and_segmenter() -> None:
    vad = EnergyVAD(threshold=0.01)
    silence = np.zeros(480, dtype=np.float32)
    speech = (np.random.randn(480).astype(np.float32) * 0.2)
    assert not vad(silence).speech
    assert vad(speech).speech

    segger = UtteranceSegmenter(
        min_speech_sec=0.05, max_utterance_sec=5.0, silence_end_sec=0.06
    )
    # ~30ms frames at 16k
    frame = (np.random.randn(480).astype(np.float32) * 0.3)
    out = None
    for _ in range(8):
        out = segger.push(frame, speech=True) or out
    for _ in range(4):
        out = segger.push(silence, speech=False) or out
    assert out is not None
    assert out.pcm.size > 0


def test_asr_preview_wake_keyword() -> None:
    class Fake:
        text = "lala 帮我记一下开会时间"
        lang = "zh"
        backend = "fake"

    eng = AsrPreviewWakeEngine(
        keywords=["lala", "啦啦"],
        preview_sec=0.01,
        cooldown_sec=0.0,
        transcribe_fn=lambda pcm: Fake(),
    )
    eng.begin_speech()
    frame = np.zeros(160, dtype=np.int16)
    hit = eng.push(frame)
    assert hit is not None
    assert hit.keyword == "lala"


def test_classify_silence() -> None:
    kind = classify_audio(np.zeros(1600, dtype=np.float32))
    assert kind.kind == "silence"


def test_digest_heuristic(listen_dirs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from localagent.listen.digest import build_daily_digest

    day = local_date_str()
    append_note(
        VoiceNote(ts=utc_now(), source="mic", mode="ambient", text="讨论了发布计划")
    )
    path = build_daily_digest(day, use_llm=False, ingest=False)
    body = path.read_text(encoding="utf-8")
    assert "语音日记" in body
    assert "讨论了发布计划" in body


def test_listen_query_routing() -> None:
    from localagent.context.router.queries import is_aware_query, is_listen_query

    assert is_listen_query("今天听到了什么")
    assert is_aware_query("今天听到了什么")
    assert is_listen_query("what did i hear this morning")


def test_profile_grant(listen_dirs: Path) -> None:
    from localagent.listen.profile import grant_source, load_profile, ungrant_source

    grant_source("mic")
    p = load_profile()
    assert p.is_granted("mic")
    ungrant_source("mic")
    assert not load_profile().is_granted("mic")


def test_wake_test_cli(listen_dirs: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from argparse import Namespace

    from localagent.listen.commands import cmd_listen

    rc = cmd_listen(Namespace(listen_action="wake", wake_action="test"))
    assert rc == 0
    out = capsys.readouterr().out
    assert "wake engine=" in out


def test_grant_cli_logs_and_persists(
    listen_dirs: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argparse import Namespace

    from localagent.listen.commands import cmd_listen
    from localagent.listen.profile import load_profile

    calls: list[tuple[str, dict]] = []

    def _fake_log_event(event_type: str, *, session_id: str | None = None, **payload):
        calls.append((event_type, payload))
        return {"type": event_type, **payload}

    monkeypatch.setattr("localagent.listen.commands.log_event", _fake_log_event)

    rc = cmd_listen(
        Namespace(listen_action="grant", sources=["mic"], yes=True)
    )
    assert rc == 0
    assert load_profile().is_granted("mic")
    out = capsys.readouterr().out
    assert "mic" in out
    assert calls and calls[0][0] == "listen.grant"
    assert calls[0][1].get("source") == "mic"
    assert "granted" in str(calls[0][1].get("summary", ""))


def test_ungrant_cli(
    listen_dirs: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from argparse import Namespace

    from localagent.listen.commands import cmd_listen
    from localagent.listen.profile import load_profile

    monkeypatch.setattr(
        "localagent.listen.commands.log_event",
        lambda *a, **k: {},
    )

    assert (
        cmd_listen(Namespace(listen_action="grant", sources=["mic"], yes=True)) == 0
    )
    assert load_profile().is_granted("mic")
    assert (
        cmd_listen(Namespace(listen_action="ungrant", sources=["mic"])) == 0
    )
    assert not load_profile().is_granted("mic")
    out = capsys.readouterr().out
    assert "mic" in out


def test_append_and_load_live(listen_dirs: Path) -> None:
    note = VoiceNote(
        ts=utc_now(),
        source="mic",
        mode="ambient",
        text="实时听到了这句话",
    )
    path = append_live(note)
    assert path.exists()
    items = load_live(limit=10)
    assert len(items) == 1
    assert items[0].text == "实时听到了这句话"
    assert "实时听到了这句话" in format_live_line(items[0])


def test_is_junk_transcript() -> None:
    from localagent.listen.asr.quality import is_junk_transcript

    assert is_junk_transcript("")
    assert is_junk_transcript(
        "1x2x3.0x2.0x3.0x3.0x.0.0x4.0.0x4.0x4.0x4.0x5.0", lang="nn"
    )
    assert is_junk_transcript("嗯嗯嗯嗯嗯嗯嗯嗯嗯嗯")
    assert is_junk_transcript("hello", no_speech_prob=0.95)
    assert not is_junk_transcript("唐山地震那一年我们在部队", lang="zh")
    assert not is_junk_transcript("杭州天气真热", lang="zh")


def test_faster_whisper_transcribe_kwargs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from localagent import config as config_mod
    from localagent.listen.asr import ollama_asr

    captured: dict = {}

    class FakeSeg:
        text = "杭州天气不错"
        no_speech_prob = 0.1

    class FakeInfo:
        language = "zh"

    class FakeModel:
        def transcribe(self, path, **kwargs):
            captured.update(kwargs)
            return iter([FakeSeg()]), FakeInfo()

    monkeypatch.setattr(ollama_asr, "_WHISPER", ("small:int8", FakeModel()))
    monkeypatch.setattr(config_mod, "LISTEN_WHISPER_MODEL", "small")
    monkeypatch.setattr(config_mod, "LISTEN_ASR_LANGUAGE", "zh")
    monkeypatch.setattr(config_mod, "LISTEN_ASR_PROMPT", "杭州,唐山")
    monkeypatch.setattr(config_mod, "LISTEN_WHISPER_BEAM_SIZE", 1)
    monkeypatch.setattr(config_mod, "LISTEN_ASR_NO_SPEECH_THRESHOLD", 0.6)

    def _fake_write(path, pcm, *, sr=None):
        Path(path).write_bytes(b"RIFF")
        return Path(path)

    monkeypatch.setattr(ollama_asr, "write_wav", _fake_write)
    result = ollama_asr._transcribe_faster_whisper(np.zeros(16000, dtype=np.float32), sr=16000)
    assert result.text == "杭州天气不错"
    assert captured.get("language") == "zh"
    assert captured.get("vad_filter") is True
    assert captured.get("condition_on_previous_text") is False
    assert captured.get("beam_size") == 1
    assert captured.get("initial_prompt") == "杭州,唐山"


def test_asr_queue_keeps_latest() -> None:
    import queue as qmod

    from localagent.listen.daemon import enqueue_keeping_latest

    q: qmod.Queue = qmod.Queue(maxsize=2)
    assert enqueue_keeping_latest(q, "a") == 0
    assert enqueue_keeping_latest(q, "b") == 0
    drops = enqueue_keeping_latest(q, "c")
    assert drops >= 1
    items = []
    while not q.empty():
        items.append(q.get_nowait())
    assert items[-1] == "c"
    assert "a" not in items or items == ["b", "c"]


def test_auto_skips_failed_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    from localagent.listen.asr import ollama_asr

    ollama_asr._FAILED_BACKENDS.clear()
    ollama_asr._LAST_BACKEND_ERROR = ""
    calls: list[str] = []

    def boom(*a, **k):
        calls.append("qwen")
        raise RuntimeError("no qwen")

    def ok_whisper(pcm, *, sr):
        calls.append("whisper")
        return ollama_asr.AsrResult(text="你好", lang="zh", backend="faster_whisper")

    monkeypatch.setattr(ollama_asr, "_transcribe_qwen_asr", boom)
    monkeypatch.setattr(ollama_asr, "_transcribe_faster_whisper", ok_whisper)
    monkeypatch.setattr(ollama_asr.config, "LISTEN_ASR_BACKEND", "auto")

    r1 = ollama_asr.transcribe_pcm(np.zeros(1600, dtype=np.float32), sr=16000)
    assert r1.text == "你好"
    assert "qwen_asr" in ollama_asr._FAILED_BACKENDS
    assert "qwen_asr: no qwen" in ollama_asr._LAST_BACKEND_ERROR
    r2 = ollama_asr.transcribe_pcm(np.zeros(1600, dtype=np.float32), sr=16000)
    assert r2.text == "你好"
    # qwen only attempted once
    assert calls.count("qwen") == 1
    assert calls.count("whisper") == 2
    ollama_asr._FAILED_BACKENDS.clear()
    ollama_asr._LAST_BACKEND_ERROR = ""


def test_qwen_backend_does_not_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    from localagent.listen.asr import ollama_asr

    ollama_asr._FAILED_BACKENDS.clear()
    ollama_asr._LAST_BACKEND_ERROR = ""
    whisper_calls = 0

    def boom(*a, **k):
        raise RuntimeError("no qwen")

    def ok_whisper(pcm, *, sr):
        nonlocal whisper_calls
        whisper_calls += 1
        return ollama_asr.AsrResult(text="不应走到这", lang="zh", backend="faster_whisper")

    monkeypatch.setattr(ollama_asr, "_transcribe_qwen_asr", boom)
    monkeypatch.setattr(ollama_asr, "_transcribe_faster_whisper", ok_whisper)
    monkeypatch.setattr(ollama_asr.config, "LISTEN_ASR_BACKEND", "qwen_asr")

    with pytest.raises(RuntimeError, match="qwen_asr: no qwen"):
        ollama_asr.transcribe_pcm(np.zeros(1600, dtype=np.float32), sr=16000)
    assert whisper_calls == 0
    assert "qwen_asr" not in ollama_asr._FAILED_BACKENDS  # only auto blacklists
    assert "qwen_asr: no qwen" in ollama_asr._LAST_BACKEND_ERROR
    ollama_asr._LAST_BACKEND_ERROR = ""

def test_mic_resample_helper() -> None:
    from localagent.listen.capture.mic import _resample_mono

    src = np.linspace(-0.5, 0.5, 48000, dtype=np.float32)
    dst = _resample_mono(src, 48000, 16000)
    assert 15900 < dst.size < 16100
    assert float(np.max(np.abs(dst))) <= 0.51


def test_live_cli_no_follow(
    listen_dirs: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from argparse import Namespace

    from localagent.listen.commands import cmd_listen

    append_live(
        VoiceNote(
            ts=utc_now(),
            source="mic",
            mode="wake",
            text="lala 记一下明天开会",
        )
    )
    rc = cmd_listen(
        Namespace(
            listen_action="live",
            no_follow=True,
            limit=20,
            source=None,
        )
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "记一下明天开会" in out


def test_asr_skip_logs_empty_and_junk(
    listen_dirs: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from localagent.listen.asr.ollama_asr import AsrResult
    from localagent.listen.daemon import AsrJob, ListenDaemon

    daemon = ListenDaemon()
    pcm = np.zeros(1600, dtype=np.float32)

    monkeypatch.setattr(
        "localagent.listen.daemon.transcribe_pcm",
        lambda _pcm: AsrResult(text="", lang="zh", backend="faster_whisper:junk"),
    )
    daemon._run_asr_job(AsrJob(source="mic", pcm=pcm, mode="ambient", duration=1.0))
    out = capsys.readouterr().out
    assert "asr skip junk" in out
    assert "faster_whisper:junk" in out

    monkeypatch.setattr(
        "localagent.listen.daemon.transcribe_pcm",
        lambda _pcm: AsrResult(text="", lang="zh", backend="faster_whisper"),
    )
    daemon._run_asr_job(AsrJob(source="mic", pcm=pcm, mode="ambient", duration=1.0))
    out = capsys.readouterr().out
    assert "asr skip empty" in out

    monkeypatch.setattr(
        "localagent.listen.daemon.transcribe_pcm",
        lambda _pcm: AsrResult(
            text="1x2x3.0x2.0x3.0x3.0",
            lang="nn",
            backend="faster_whisper",
        ),
    )
    daemon._run_asr_job(AsrJob(source="mic", pcm=pcm, mode="ambient", duration=1.0))
    out = capsys.readouterr().out
    assert "asr skip junk" in out


def test_live_follow_chunk_reads_utf8(listen_dirs: Path) -> None:
    from localagent.listen.commands import _parse_live_line, read_live_follow_chunk

    path = listen_dirs / "live.jsonl"
    first = VoiceNote(ts=utc_now(), source="mic", mode="ambient", text="第一句")
    append_live(first)
    offset = path.stat().st_size
    append_live(
        VoiceNote(ts=utc_now(), source="mic", mode="ambient", text="你好世界")
    )
    chunk, new_offset = read_live_follow_chunk(path, offset)
    assert new_offset == path.stat().st_size
    text = chunk.decode("utf-8")
    note = _parse_live_line(text.strip(), source=None)
    assert note is not None
    assert note.text == "你好世界"


def test_speaker_registry_clusters(listen_dirs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from localagent.listen.speaker import SpeakersRegistry

    monkeypatch.setattr("localagent.config.LISTEN_SPEAKER_THRESHOLD", 0.9)
    monkeypatch.setattr("localagent.config.LISTEN_SPEAKER_MAX", 8)
    reg = SpeakersRegistry()
    a = np.zeros(40, dtype=np.float32)
    a[0] = 1.0
    b = a.copy()
    c = np.zeros(40, dtype=np.float32)
    c[-1] = 1.0

    first = reg.assign_embedding(a)
    second = reg.assign_embedding(b)
    third = reg.assign_embedding(c)
    assert first.speaker_id == second.speaker_id
    assert not second.is_new
    assert third.speaker_id != first.speaker_id
    assert third.is_new
    assert (listen_dirs / "speakers.json").is_file()

    reg.rename(first.speaker_id, "我")
    assert reg.display_name(first.speaker_id) == "我"


def test_origin_dual_track_bleed(listen_dirs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from localagent.listen.classify.origin import (
        SystemTranscriptBuffer,
        classify_origin,
        text_overlap_ratio,
    )

    monkeypatch.setattr("localagent.config.LISTEN_ORIGIN_BLEED_TEXT_RATIO", 0.35)
    assert text_overlap_ratio("唐山地震在哪", "唐山地震 在哪") > 0.5

    sys_res = classify_origin(
        source="system_audio",
        text="电影对白一段",
        system_granted=True,
        kind="speech",
    )
    assert sys_res.origin == "playback"
    assert sys_res.reason == "system_track"

    buf = SystemTranscriptBuffer(window_sec=60)
    buf.add("今天天气不错我们出去走走")
    bleed = classify_origin(
        source="mic",
        text="今天天气不错我们出去走走吧",
        system_granted=True,
        buffer=buf,
    )
    assert bleed.origin == "playback"
    assert bleed.reason == "mic_bleed"

    room = classify_origin(
        source="mic",
        text="帮我记一下开会时间",
        system_granted=True,
        buffer=buf,
    )
    assert room.origin == "environment"
    assert room.confidence == "high"

    low = classify_origin(
        source="mic",
        text="随便说一句",
        system_granted=False,
        buffer=None,
    )
    assert low.origin == "environment"
    assert low.confidence == "low"


def test_note_tags_and_prefetch_groups(listen_dirs: Path) -> None:
    from localagent.listen.context import format_notes_by_origin

    env = VoiceNote(
        ts=utc_now(),
        source="mic",
        mode="ambient",
        text="现场说话",
        data={
            "origin": "environment",
            "speaker_id": "spk_01",
            "speaker_label": "我",
        },
    )
    play = VoiceNote(
        ts=utc_now(),
        source="system_audio",
        mode="ambient",
        text="电影台词",
        data={
            "origin": "playback",
            "speaker_id": "spk_02",
            "speaker_label": "spk_02",
        },
    )
    append_note(env)
    append_live(env)
    line = format_live_line(env)
    assert "environment" in line
    assert "我" in line
    grouped = format_notes_by_origin([env, play])
    assert "现场/环境人声" in grouped
    assert "视频/音频播放" in grouped
    assert "现场说话" in grouped
    assert "电影台词" in grouped


def test_asr_job_writes_origin_and_speaker(
    listen_dirs: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from localagent.listen.asr.ollama_asr import AsrResult
    from localagent.listen.daemon import AsrJob, ListenDaemon

    pcm = (np.random.randn(16000).astype(np.float32) * 0.2)
    monkeypatch.setattr(
        "localagent.listen.daemon.transcribe_pcm",
        lambda _pcm: AsrResult(text="你好世界", lang="zh", backend="fake"),
    )
    monkeypatch.setattr("localagent.listen.daemon.is_junk_transcript", lambda *a, **k: False)

    daemon = ListenDaemon()
    daemon._system_granted = True
    daemon._run_asr_job(
        AsrJob(
            source="system_audio",
            pcm=pcm,
            mode="ambient",
            duration=1.0,
            kind="speech",
            kind_score=0.5,
            kind_reason="default_speech",
        )
    )
    notes = load_notes(local_date_str())
    assert notes
    data = notes[-1].data
    assert data.get("origin") == "playback"
    assert data.get("speaker_id", "").startswith("spk_")
    assert data.get("kind") == "speech"


def test_speakers_cli_rename(
    listen_dirs: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from argparse import Namespace

    from localagent.listen.commands import cmd_listen
    from localagent.listen.speaker import SpeakersRegistry

    reg = SpeakersRegistry()
    vec = np.zeros(40, dtype=np.float32)
    vec[0] = 1.0
    assigned = reg.assign_embedding(vec)
    assert (
        cmd_listen(
            Namespace(
                listen_action="speaker",
                speaker_action="rename",
                speaker_id=assigned.speaker_id,
                label="室友",
            )
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "室友" in out
    assert cmd_listen(Namespace(listen_action="speakers", speakers_action="list")) == 0
    out = capsys.readouterr().out
    assert assigned.speaker_id in out
    assert "室友" in out


def _harmonic_buzz(f0: float, *, sr: int = 16000, sec: float = 1.5) -> np.ndarray:
    """Synthetic voiced tone with harmonics (different F0 → different timbre)."""
    t = np.arange(int(sr * sec), dtype=np.float32) / float(sr)
    y = np.zeros_like(t)
    for h in range(1, 8):
        y += (1.0 / h) * np.sin(2.0 * np.pi * f0 * h * t)
    y *= 0.7 + 0.3 * np.sin(2.0 * np.pi * 3.0 * t)
    peak = float(np.max(np.abs(y))) + 1e-9
    return (y / peak * 0.35).astype(np.float32)


def test_speaker_embed_separates_different_f0(
    listen_dirs: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from localagent.listen.speaker import SpeakersRegistry, cosine_similarity, embed_pcm

    monkeypatch.setattr("localagent.config.LISTEN_SPEAKER_THRESHOLD", 0.88)
    monkeypatch.setattr("localagent.config.LISTEN_SAMPLE_RATE", 16000)

    low = _harmonic_buzz(120.0)
    high = _harmonic_buzz(220.0)
    e_low = embed_pcm(low, sr=16000)
    e_high = embed_pcm(high, sr=16000)
    e_low2 = embed_pcm(low, sr=16000)

    assert cosine_similarity(e_low, e_low2) >= 0.95
    assert cosine_similarity(e_low, e_high) < 0.88

    reg = SpeakersRegistry()
    a = reg.assign_pcm(low)
    b = reg.assign_pcm(high)
    c = reg.assign_pcm(low)
    assert a.speaker_id != b.speaker_id
    assert a.speaker_id == c.speaker_id


def test_speakers_reset_cli(
    listen_dirs: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from argparse import Namespace

    from localagent.listen.commands import cmd_listen
    from localagent.listen.speaker import SpeakersRegistry, load_registry

    reg = SpeakersRegistry()
    vec = np.zeros(43, dtype=np.float32)
    vec[0] = 1.0
    reg.assign_embedding(vec)
    assert load_registry().list_speakers()
    assert (
        cmd_listen(Namespace(listen_action="speakers", speakers_action="reset")) == 0
    )
    out = capsys.readouterr().out
    assert "清空" in out or "cleared" in out.lower() or "已清空" in out
    assert load_registry().list_speakers() == []
    assert (listen_dirs / "speakers.json").is_file()
