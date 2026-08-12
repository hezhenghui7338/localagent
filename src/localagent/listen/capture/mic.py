"""Microphone capture via sounddevice (optional extra)."""

from __future__ import annotations

import logging
import queue
from collections.abc import Iterator
from typing import Any

import numpy as np

from localagent.listen.audio_util import sample_rate

logger = logging.getLogger(__name__)


def _resample_mono(pcm: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    if src_sr == dst_sr or pcm.size == 0:
        return pcm
    n_dst = int(round(pcm.size * float(dst_sr) / float(src_sr)))
    if n_dst <= 0:
        return np.zeros(0, dtype=pcm.dtype)
    x_old = np.linspace(0.0, 1.0, num=pcm.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=n_dst, endpoint=False)
    out = np.interp(x_new, x_old, pcm.astype(np.float64))
    return out.astype(pcm.dtype)


def resolve_input_device(sd: Any, device: int | str | None = None) -> int | str | None:
    """Pick a usable input device; prefer explicit, else PortAudio default."""
    if device is not None:
        return device
    try:
        default_in = sd.default.device[0]
        if default_in is not None and int(default_in) >= 0:
            return int(default_in)
    except Exception:  # noqa: BLE001
        pass
    try:
        for i, dev in enumerate(sd.query_devices()):
            if int(dev.get("max_input_channels") or 0) > 0:
                return i
    except Exception:  # noqa: BLE001
        pass
    return None


class MicCapture:
    """Non-blocking mic reader that yields int16 mono frames at pipeline sample rate."""

    def __init__(
        self,
        *,
        frame_ms: int = 30,
        device: int | str | None = None,
    ) -> None:
        try:
            import sounddevice as sd  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "sounddevice not installed; pip install 'la-localagent[listen]'"
            ) from exc
        self._sd = sd
        self.device = resolve_input_device(sd, device)
        self.target_sr = sample_rate()
        self.capture_sr = self.target_sr
        self.frame_ms = frame_ms
        self.frame_samples = max(1, int(self.target_sr * frame_ms / 1000))
        self._q: queue.Queue[np.ndarray] = queue.Queue(maxsize=64)
        self._stream: Any = None
        self._closed = False
        self._frames_seen = 0

    def _callback(self, indata, frames, time_info, status) -> None:  # noqa: ANN001
        if status:
            logger.warning("mic status: %s", status)
        if self._closed:
            return
        mono = np.asarray(indata[:, 0] if indata.ndim > 1 else indata, dtype=np.float32)
        if self.capture_sr != self.target_sr:
            mono = _resample_mono(mono, self.capture_sr, self.target_sr).astype(np.float32)
        pcm = (np.clip(mono, -1.0, 1.0) * 32767.0).astype(np.int16)
        self._frames_seen += 1
        try:
            self._q.put_nowait(pcm.copy())
        except queue.Full:
            try:
                self._q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._q.put_nowait(pcm.copy())
            except queue.Full:
                pass

    def _candidate_rates(self) -> list[int]:
        rates = [self.target_sr]
        try:
            info = self._sd.query_devices(self.device)
            native = int(float(info.get("default_samplerate") or 0))
            if native and native not in rates:
                rates.append(native)
        except Exception:  # noqa: BLE001
            pass
        for extra in (48000, 44100, 16000):
            if extra not in rates:
                rates.append(extra)
        return rates

    def start(self) -> None:
        self._closed = False
        self._frames_seen = 0
        errors: list[str] = []
        for sr in self._candidate_rates():
            blocksize = max(1, int(sr * self.frame_ms / 1000))
            try:
                self._sd.check_input_settings(
                    device=self.device,
                    channels=1,
                    dtype="float32",
                    samplerate=sr,
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"sr={sr} check: {exc}")
                continue
            try:
                stream = self._sd.InputStream(
                    samplerate=sr,
                    channels=1,
                    dtype="float32",
                    blocksize=blocksize,
                    device=self.device,
                    callback=self._callback,
                )
                stream.start()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"sr={sr} open: {exc}")
                continue
            self._stream = stream
            self.capture_sr = sr
            self.frame_samples = max(1, int(self.target_sr * self.frame_ms / 1000))
            logger.info(
                "mic opened device=%s capture_sr=%s target_sr=%s blocksize=%s",
                self.device,
                sr,
                self.target_sr,
                blocksize,
            )
            print(
                f"[listen] mic ok device={self.device!r} capture_sr={sr} → {self.target_sr}",
                flush=True,
            )
            return

        hint = (
            "macOS: System Settings → Privacy & Security → Microphone — "
            "allow Terminal (or the `la` binary). "
            "If started via launchd, stop it and run: la listen daemon run"
        )
        detail = "; ".join(errors[-3:]) if errors else "unknown"
        raise RuntimeError(f"failed to open microphone ({detail}). {hint}")

    def stop(self) -> None:
        self._closed = True
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:  # noqa: BLE001
                pass
            self._stream = None

    def frames(self, *, timeout: float = 0.5) -> Iterator[np.ndarray]:
        while not self._closed:
            try:
                yield self._q.get(timeout=timeout)
            except queue.Empty:
                continue

    def read(self, timeout: float = 0.5) -> np.ndarray | None:
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None

    @property
    def frames_seen(self) -> int:
        return self._frames_seen


def describe_access() -> list[str]:
    return [
        "macOS Microphone permission (System Settings → Privacy → Microphone)",
        "Allow Terminal / iTerm when using `la listen daemon run`",
        "launchd KeepAlive may lack mic TCC — prefer foreground run to verify",
        "Default input device via CoreAudio / sounddevice",
    ]
