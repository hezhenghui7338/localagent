"""System audio capture — ScreenCaptureKit helper or loopback device."""

from __future__ import annotations

import logging
import os
import queue
import shutil
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np

from localagent.listen.audio_util import sample_rate

logger = logging.getLogger(__name__)

_SWIFT_HELPER = Path(__file__).resolve().parents[1] / "native" / "ListenSystemAudio.swift"


def describe_access() -> list[str]:
    return [
        "macOS Screen Recording permission (even for audio-only ScreenCaptureKit)",
        "OR a loopback device (BlackHole 2ch) selected as system input",
        "Music is classified and skipped; speech from meetings/podcasts is transcribed",
    ]


def find_loopback_device() -> int | str | None:
    """Return sounddevice index/name for common loopback drivers."""
    try:
        import sounddevice as sd  # type: ignore
    except ImportError:
        return None
    names = [
        "BlackHole 2ch",
        "BlackHole",
        "LA Listen",
        "Loopback",
        "Multi-Output Device",
    ]
    try:
        devices = sd.query_devices()
    except Exception:  # noqa: BLE001
        return None
    for i, dev in enumerate(devices):
        name = str(dev.get("name") or "")
        max_in = int(dev.get("max_input_channels") or 0)
        if max_in <= 0:
            continue
        for needle in names:
            if needle.lower() in name.lower():
                return i
    return None


class SystemAudioCapture:
    """Capture system audio as int16 mono frames.

    Preference order:
    1. Compiled / swift helper using ScreenCaptureKit (stdout PCM s16le)
    2. Loopback input device via sounddevice (BlackHole etc.)
    """

    def __init__(self, *, frame_ms: int = 30, device: int | str | None = None) -> None:
        self.sr = sample_rate()
        self.frame_samples = max(1, int(self.sr * frame_ms / 1000))
        self.device = device if device is not None else find_loopback_device()
        self._q: queue.Queue[np.ndarray] = queue.Queue(maxsize=64)
        self._closed = False
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._stream: Any = None
        self.backend = ""

    def start(self) -> None:
        self._closed = False
        if self._try_start_sck():
            return
        if self.device is not None:
            self._start_sounddevice(self.device)
            return
        raise RuntimeError(
            "No system-audio source. Grant Screen Recording and ensure Swift is available, "
            "or install BlackHole and create a Multi-Output Device."
        )

    def _try_start_sck(self) -> bool:
        if os.uname().sysname != "Darwin":
            return False
        helper = _SWIFT_HELPER
        if not helper.is_file():
            return False
        swift = shutil.which("swift")
        if not swift:
            return False
        try:
            self._proc = subprocess.Popen(
                [swift, str(helper), str(self.sr)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except OSError as exc:
            logger.info("ScreenCaptureKit helper failed to start: %s", exc)
            return False
        self.backend = "screencapturekit"
        self._thread = threading.Thread(target=self._read_proc_stdout, daemon=True)
        self._thread.start()
        # If process dies immediately, fall through
        import time

        time.sleep(0.4)
        if self._proc.poll() is not None:
            err = b""
            try:
                err = self._proc.stderr.read() if self._proc.stderr else b""
            except Exception:  # noqa: BLE001
                pass
            logger.info(
                "ScreenCaptureKit helper exited early: %s",
                err.decode("utf-8", errors="replace")[:300],
            )
            self._proc = None
            return False
        return True

    def _read_proc_stdout(self) -> None:
        assert self._proc and self._proc.stdout
        nbytes = self.frame_samples * 2
        while not self._closed:
            try:
                raw = self._proc.stdout.read(nbytes)
            except Exception:  # noqa: BLE001
                break
            if not raw:
                break
            if len(raw) < nbytes:
                raw = raw + b"\x00" * (nbytes - len(raw))
            pcm = np.frombuffer(raw, dtype=np.int16).copy()
            try:
                self._q.put_nowait(pcm)
            except queue.Full:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    pass

    def _start_sounddevice(self, device: int | str) -> None:
        try:
            import sounddevice as sd  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "sounddevice not installed; pip install 'la-localagent[listen]'"
            ) from exc

        def callback(indata, frames, time_info, status):  # noqa: ANN001
            if status:
                logger.debug("system_audio status: %s", status)
            if self._closed:
                return
            mono = np.asarray(
                indata[:, 0] if indata.ndim > 1 else indata, dtype=np.float32
            )
            pcm = (np.clip(mono, -1.0, 1.0) * 32767.0).astype(np.int16)
            try:
                self._q.put_nowait(pcm.copy())
            except queue.Full:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    pass

        self._stream = sd.InputStream(
            samplerate=self.sr,
            channels=1,
            dtype="float32",
            blocksize=self.frame_samples,
            device=device,
            callback=callback,
        )
        self._stream.start()
        self.backend = f"loopback:{device}"

    def stop(self) -> None:
        self._closed = True
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:  # noqa: BLE001
                pass
            self._stream = None
        if self._proc is not None:
            try:
                self._proc.terminate()
            except Exception:  # noqa: BLE001
                pass
            self._proc = None

    def read(self, timeout: float = 0.5) -> np.ndarray | None:
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None

    def frames(self, *, timeout: float = 0.5) -> Iterator[np.ndarray]:
        while not self._closed:
            frame = self.read(timeout=timeout)
            if frame is not None:
                yield frame
