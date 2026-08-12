"""Listen daemon — VAD + wake「lala」+ ambient ASR pipeline."""

from __future__ import annotations

import logging
import os
import queue
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Any

import numpy as np

from localagent import config
from localagent.listen.asr import is_junk_transcript, transcribe_pcm
from localagent.listen.audio_util import rms_energy, sample_rate, write_wav
from localagent.listen.classify.audio_kind import classify_audio
from localagent.listen.classify.origin import SystemTranscriptBuffer, classify_origin
from localagent.listen.gate.segmenter import UtteranceSegmenter
from localagent.listen.gate.vad import build_vad
from localagent.listen.gate.wakeword import AsrPreviewWakeEngine, WakeWordEngine, build_wake_engine
from localagent.listen.profile import load_profile
from localagent.listen.speaker import SpeakersRegistry, load_registry
from localagent.listen.store import append_live, append_note
from localagent.listen.types import VoiceNote, utc_now

logger = logging.getLogger(__name__)

# Keep only the freshest jobs; drop stale audio when ASR is slower than realtime.
_ASR_QUEUE_MAX = 2


class Mode(Enum):
    IDLE = auto()
    SPEECH = auto()
    WAKE_SESSION = auto()


@dataclass
class TrackState:
    name: str
    segmenter: UtteranceSegmenter = field(default_factory=UtteranceSegmenter)
    mode: Mode = Mode.IDLE
    wake_until: float = 0.0
    speech_started: bool = False


@dataclass
class AsrJob:
    source: str
    pcm: np.ndarray
    mode: str
    duration: float
    kind: str = ""
    kind_score: float = 0.0
    kind_reason: str = ""


class ListenDaemon:
    def __init__(self) -> None:
        self._stop = threading.Event()
        self._vad = build_vad()
        self._wake: WakeWordEngine = build_wake_engine(transcribe_fn=transcribe_pcm)
        self._mic = None
        self._sys = None
        self._threads: list[threading.Thread] = []
        self._asr_q: queue.Queue[AsrJob | None] = queue.Queue(maxsize=_ASR_QUEUE_MAX)
        self._asr_busy = False
        self._asr_dropped = 0
        self._last_heartbeat = 0.0
        self._last_skip_log = 0.0
        self._skip_log_lock = threading.Lock()
        self._speakers: SpeakersRegistry = load_registry()
        self._system_buffer = SystemTranscriptBuffer()
        self._system_granted = False

    def stop(self) -> None:
        self._stop.set()
        for cap in (self._mic, self._sys):
            if cap is not None:
                try:
                    cap.stop()
                except Exception:  # noqa: BLE001
                    pass
        # Unblock ASR worker
        try:
            self._asr_q.put_nowait(None)
        except queue.Full:
            try:
                self._asr_q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._asr_q.put_nowait(None)
            except queue.Full:
                pass

    def asr_queue_size(self) -> int:
        return int(self._asr_q.qsize())

    def run_forever(self) -> int:
        config.ensure_data_dirs()
        profile = load_profile()
        if not profile.any_granted():
            print("[listen] no sources granted; run: la listen grant all", file=sys.stderr)
            return 1
        if profile.paused or config.LISTEN_PAUSE:
            print("[listen] paused (la listen resume / unset LA_LISTEN_PAUSE)", file=sys.stderr)
            return 0

        self._system_granted = profile.is_granted("system_audio")
        self._speakers = load_registry()
        if profile.is_granted("mic") and not self._system_granted:
            print(
                "[listen] tip: grant system_audio too (la listen grant all) "
                "to tag TV/media bleed vs room speech",
                flush=True,
            )

        Path(config.LISTEN_DAEMON_PID_FILE).write_text(str(os.getpid()), encoding="utf-8")
        signal.signal(signal.SIGTERM, lambda *_: self.stop())
        signal.signal(signal.SIGINT, lambda *_: self.stop())

        try:
            from localagent.listen.asr import asr_status_summary

            print(f"[listen] ASR · {asr_status_summary()}", flush=True)
        except Exception:  # noqa: BLE001
            pass

        worker = threading.Thread(target=self._asr_worker, daemon=True, name="listen-asr-worker")
        worker.start()
        self._threads.append(worker)

        if profile.is_granted("mic"):
            from localagent.listen.capture.mic import MicCapture

            try:
                self._mic = MicCapture()
                self._mic.start()
            except Exception as exc:  # noqa: BLE001
                logger.error("mic start failed: %s", exc)
                print(f"[listen] mic unavailable: {exc}", file=sys.stderr, flush=True)
                self._mic = None
            if self._mic is not None:
                t = threading.Thread(
                    target=self._run_track,
                    args=("mic", self._mic, profile),
                    daemon=True,
                    name="listen-mic",
                )
                t.start()
                self._threads.append(t)

        if profile.is_granted("system_audio"):
            from localagent.listen.capture.system_audio import SystemAudioCapture

            try:
                self._sys = SystemAudioCapture()
                self._sys.start()
                t = threading.Thread(
                    target=self._run_track,
                    args=("system", self._sys, profile),
                    daemon=True,
                    name="listen-system",
                )
                t.start()
                self._threads.append(t)
            except Exception as exc:  # noqa: BLE001
                logger.error("system_audio start failed: %s", exc)
                print(f"[listen] system_audio unavailable: {exc}", file=sys.stderr)

        if self._mic is None and self._sys is None:
            print("[listen] no capture threads started", file=sys.stderr)
            self.stop()
            return 1

        print(
            f"[listen] daemon running pid={os.getpid()} "
            f"wake={'on' if profile.wake_enabled else 'off'} "
            f"ambient={'on' if profile.ambient_enabled else 'off'}",
            flush=True,
        )
        health_deadline = time.monotonic() + 5.0
        health_checked = self._mic is None
        while not self._stop.is_set():
            now = time.monotonic()
            if not health_checked and now >= health_deadline:
                health_checked = True
                seen = int(getattr(self._mic, "frames_seen", 0) or 0)
                if seen <= 0:
                    print(
                        "[listen] warning: mic opened but no audio frames yet — "
                        "check Microphone privacy for this process; "
                        "try: la listen daemon stop && la listen daemon run",
                        file=sys.stderr,
                        flush=True,
                    )
                else:
                    print(f"[listen] mic frames ok ({seen} in ~5s)", flush=True)
            if now - self._last_heartbeat >= 10.0:
                self._last_heartbeat = now
                frames = (
                    int(getattr(self._mic, "frames_seen", 0) or 0)
                    if self._mic is not None
                    else 0
                )
                if frames > 0:
                    print(
                        f"[listen] listening… frames={frames} "
                        f"asr_busy={'yes' if self._asr_busy else 'no'} "
                        f"queue={self.asr_queue_size()} dropped={self._asr_dropped}",
                        flush=True,
                    )
            time.sleep(0.5)
            if config.LISTEN_PAUSE:
                self.stop()
                break
        for t in self._threads:
            t.join(timeout=2.0)
        try:
            Path(config.LISTEN_DAEMON_PID_FILE).unlink(missing_ok=True)
        except OSError:
            pass
        print("[listen] daemon stopped", flush=True)
        return 0

    def _run_track(self, source: str, capture: Any, profile: Any) -> None:
        state = TrackState(name=source)
        note_source = "system_audio" if source == "system" else "mic"
        while not self._stop.is_set():
            frame = capture.read(timeout=0.3)
            if frame is None:
                continue
            try:
                self._process_frame(note_source, frame, state, profile)
            except Exception:  # noqa: BLE001
                logger.exception("listen frame error on %s", note_source)

    def _process_frame(
        self,
        source: str,
        frame: np.ndarray,
        state: TrackState,
        profile: Any,
    ) -> None:
        now = time.monotonic()
        vad = self._vad(frame)
        in_wake = state.mode == Mode.WAKE_SESSION and now < state.wake_until

        if in_wake:
            seg = state.segmenter.push(frame, speech=vad.speech)
            if seg is not None or now >= state.wake_until:
                if seg is None:
                    seg = state.segmenter.flush()
                state.mode = Mode.IDLE
                state.wake_until = 0.0
                if seg is not None:
                    self._submit_asr(source, seg.pcm, mode="wake", duration=seg.duration_sec)
            return

        if state.mode == Mode.WAKE_SESSION and now >= state.wake_until:
            seg = state.segmenter.flush()
            state.mode = Mode.IDLE
            if seg is not None:
                self._submit_asr(source, seg.pcm, mode="wake", duration=seg.duration_sec)

        if not vad.speech:
            if state.mode == Mode.SPEECH and profile.ambient_enabled:
                seg = state.segmenter.push(frame, speech=False)
                if seg is not None:
                    self._maybe_ambient(source, seg.pcm, seg.duration_sec)
                    state.mode = Mode.IDLE
                    state.speech_started = False
            return

        if (
            profile.wake_enabled
            and source == "mic"
            and not isinstance(self._wake, AsrPreviewWakeEngine)
        ):
            hit = self._wake.push(frame)
            if hit is not None:
                logger.info("wake hit keyword=%s backend=%s", hit.keyword, hit.backend)
                state.mode = Mode.WAKE_SESSION
                state.wake_until = now + float(config.LISTEN_WAKE_SESSION_SEC)
                state.segmenter.reset()
                state.speech_started = False
                state.segmenter.push(frame, speech=True)
                return

        if not profile.ambient_enabled and not (
            profile.wake_enabled and isinstance(self._wake, AsrPreviewWakeEngine)
        ):
            return

        if source == "system_audio":
            kind = classify_audio(frame)
            if kind.kind in ("music", "silence", "noise"):
                if state.mode == Mode.SPEECH:
                    state.segmenter.reset()
                    state.mode = Mode.IDLE
                    state.speech_started = False
                return

        state.mode = Mode.SPEECH
        state.speech_started = True
        seg = state.segmenter.push(frame, speech=True)
        if seg is not None:
            self._maybe_ambient(source, seg.pcm, seg.duration_sec)
            state.mode = Mode.IDLE
            state.speech_started = False

    def _maybe_ambient(self, source: str, pcm: np.ndarray, duration: float) -> None:
        kind_name = ""
        kind_score = 0.0
        kind_reason = ""
        if source == "system_audio":
            kind = classify_audio(pcm)
            kind_name, kind_score, kind_reason = kind.kind, kind.score, kind.reason
            if kind.kind != "speech":
                logger.debug("skip ambient %s kind=%s", source, kind.kind)
                return
        self._submit_asr(
            source,
            pcm,
            mode="ambient",
            duration=duration,
            kind=kind_name,
            kind_score=kind_score,
            kind_reason=kind_reason,
        )

    def _text_has_wake(self, text: str) -> bool:
        lowered = (text or "").strip().lower()
        compact = "".join(ch for ch in lowered if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
        for kw in config.LISTEN_WAKE_KEYWORDS:
            needle = kw.lower().replace(" ", "")
            if not needle:
                continue
            if lowered.startswith(kw.lower()) or compact.startswith(needle):
                return True
            if needle in compact[: max(8, len(needle) + 2)]:
                return True
        return False

    def _enqueue_asr(self, job: AsrJob) -> None:
        """Push job; if full, drop oldest so the newest audio is kept."""
        while True:
            try:
                self._asr_q.put_nowait(job)
                qn = self.asr_queue_size()
                print(
                    f"[listen] asr queue={qn} busy={'yes' if self._asr_busy else 'no'} "
                    f"({job.mode}/{job.source} {job.duration:.1f}s)",
                    flush=True,
                )
                return
            except queue.Full:
                try:
                    old = self._asr_q.get_nowait()
                    if old is None:
                        # shutdown sentinel — put back and bail
                        try:
                            self._asr_q.put_nowait(None)
                        except queue.Full:
                            pass
                        return
                    self._asr_dropped += 1
                    logger.info(
                        "asr drop stale %s/%s %.1fs (dropped=%s)",
                        old.mode,
                        old.source,
                        old.duration,
                        self._asr_dropped,
                    )
                except queue.Empty:
                    pass

    def _log_asr_skip(
        self,
        reason: str,
        *,
        backend: str = "",
        preview: str = "",
        min_interval_sec: float = 0.0,
    ) -> None:
        """Print a visible skip line; optionally rate-limit chatty paths (e.g. low-RMS)."""
        now = time.monotonic()
        with self._skip_log_lock:
            if min_interval_sec > 0 and now - self._last_skip_log < min_interval_sec:
                return
            self._last_skip_log = now
        backend_bit = f" backend={backend}" if backend else ""
        preview_bit = f" {preview[:60]}" if preview else ""
        print(f"[listen] asr skip {reason}{backend_bit}{preview_bit}", flush=True)

    def _submit_asr(
        self,
        source: str,
        pcm: np.ndarray,
        *,
        mode: str,
        duration: float,
        kind: str = "",
        kind_score: float = 0.0,
        kind_reason: str = "",
    ) -> None:
        if rms_energy(pcm) < float(config.LISTEN_MIN_SEGMENT_RMS):
            self._log_asr_skip(
                "low_rms",
                preview=f"{mode}/{source} {duration:.1f}s",
                min_interval_sec=5.0,
            )
            return
        self._enqueue_asr(
            AsrJob(
                source=source,
                pcm=pcm.copy(),
                mode=mode,
                duration=duration,
                kind=kind,
                kind_score=kind_score,
                kind_reason=kind_reason,
            )
        )

    def _asr_worker(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._asr_q.get(timeout=0.4)
            except queue.Empty:
                continue
            if job is None:
                return
            self._asr_busy = True
            t0 = time.monotonic()
            try:
                self._run_asr_job(job)
            finally:
                elapsed = time.monotonic() - t0
                self._asr_busy = False
                print(f"[listen] asr done {elapsed:.1f}s", flush=True)

    def _run_asr_job(self, job: AsrJob) -> None:
        source, pcm, mode, duration = job.source, job.pcm, job.mode, job.duration
        try:
            if config.LISTEN_SAVE_RING_WAV:
                path = Path(config.LISTEN_RING_DIR) / f"{int(time.time() * 1000)}.wav"
                write_wav(path, pcm, sr=sample_rate())
            result = transcribe_pcm(pcm)
            text = (result.text or "").strip()
            backend = (result.backend or "").strip()
            if not text:
                reason = "junk" if backend.endswith(":junk") else "empty"
                self._log_asr_skip(reason, backend=backend or "-")
                return
            if is_junk_transcript(
                text,
                lang=result.lang,
                no_speech_prob=result.no_speech_prob,
                no_speech_threshold=float(config.LISTEN_ASR_NO_SPEECH_THRESHOLD),
            ):
                logger.info("drop junk transcript: %r", text[:80])
                self._log_asr_skip("junk", backend=backend or "-", preview=text)
                return
            note_mode = mode
            if (
                mode == "ambient"
                and source == "mic"
                and isinstance(self._wake, AsrPreviewWakeEngine)
                and self._text_has_wake(text)
            ):
                note_mode = "wake"
                logger.info("wake hit via ASR-preview transcript")
            if note_mode == "wake":
                lowered = text.lower().strip()
                kws = [k.lower() for k in config.LISTEN_WAKE_KEYWORDS]
                if any(
                    lowered == k or lowered.replace(" ", "") == k.replace(" ", "")
                    for k in kws
                ):
                    self._log_asr_skip("wake_only", backend=backend or "-", preview=text)
                    return

            speaker = self._speakers.assign_pcm(pcm)
            origin = classify_origin(
                source=source,
                text=text,
                system_granted=self._system_granted,
                buffer=self._system_buffer,
                kind=job.kind or ("speech" if source == "system_audio" else ""),
            )
            if source == "system_audio":
                self._system_buffer.add(text, speaker_id=speaker.speaker_id)

            data: dict[str, Any] = {
                "asr_backend": result.backend,
                "origin": origin.origin,
                "origin_reason": origin.reason,
                "origin_confidence": origin.confidence,
            }
            if origin.match_score:
                data["origin_match_score"] = round(float(origin.match_score), 3)
            if speaker.speaker_id:
                data["speaker_id"] = speaker.speaker_id
                data["speaker_label"] = speaker.speaker_label
                data["speaker_score"] = round(float(speaker.score), 3)
            if job.kind:
                data["kind"] = job.kind
                data["kind_score"] = round(float(job.kind_score), 4)
                data["kind_reason"] = job.kind_reason

            note = VoiceNote(
                ts=utc_now(),
                source=source,
                mode=note_mode,
                text=text,
                lang=result.lang,
                duration_sec=duration,
                data=data,
            )
            path = append_note(note)
            append_live(note)
            spk = speaker.speaker_label or speaker.speaker_id or "-"
            print(
                f"[listen] note {note_mode}/{source}/{origin.origin}/{spk}: "
                f"{text[:100]} → {path.name}",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("ASR failed: %s", exc)
            print(f"[listen] ASR error: {exc}", file=sys.stderr, flush=True)


def enqueue_keeping_latest(
    q: queue.Queue,
    item: Any,
    *,
    maxsize: int | None = None,
) -> int:
    """Test helper: put item into bounded queue, dropping oldest on overflow. Returns drops."""
    drops = 0
    while True:
        try:
            q.put_nowait(item)
            return drops
        except queue.Full:
            try:
                q.get_nowait()
                drops += 1
            except queue.Empty:
                pass


def run_daemon() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return ListenDaemon().run_forever()
