"""Event recorder: write a WAV around every confirmed detection.

Keeps a rolling pre-buffer of recent audio windows so a saved clip includes a
few seconds from *before* the alarm confirmed, then appends `post_seconds` of
live audio and writes a mono 16-bit WAV. Oldest files beyond `max_files` are
pruned.

Off by default (`[recording] enabled = false`). The pre-buffer is a shared
`RollingBuffer`: it fills whenever recording *or* a clip attachment is enabled,
so an attachment has audio even with recording off. With everything off,
nothing is buffered.
"""
import io
import logging
import os
import math
import wave
from collections import deque
from datetime import datetime
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

# Longest clip ever attached to a notification: 15 s of 16 kHz mono 16-bit WAV
# is ~480 KB, well under ntfy.sh's attachment limit.
CLIP_MAX_SECONDS = 15.0


def buffer_needed(config: dict) -> bool:
    """True if any feature reads recent audio: recording or an attachment."""
    rec = config.get("recording", {}) or {}
    ntf = config.get("notification", {}) or {}
    return bool(rec.get("enabled", False) or ntf.get("attach_on_alert", False)
                or ntf.get("attach_on_ambiguous", False))


def wav_bytes(audio: np.ndarray, sample_rate: int) -> bytes:
    """Encode float audio (-1..1) as an in-memory mono 16-bit WAV."""
    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


class RollingBuffer:
    """The last few seconds of audio windows, shared by the recorder and
    clip attachments.

    Capacity is `max(pre_seconds, CLIP_MAX_SECONDS)`: big enough for both
    users (~30 windows = ~1 MB of float32 at 16 kHz). Inactive (append is a
    no-op, nothing held) unless `buffer_needed(config)`.
    """

    def __init__(self, config: dict, buffer: RollingBuffer | None = None):
        rec = config.get("recording", {}) or {}
        window_seconds = float(config["audio"]["window_seconds"])
        seconds = max(float(rec.get("pre_seconds", 5)), CLIP_MAX_SECONDS)
        self.active = buffer_needed(config)
        self.window_seconds = window_seconds
        self._windows = deque(maxlen=max(1, math.ceil(seconds / window_seconds)))

    def append(self, window: np.ndarray) -> None:
        if self.active:
            self._windows.append(window.copy())

    def last(self, n: int) -> list[np.ndarray]:
        """The most recent `n` windows (fewer if not filled yet), oldest first."""
        if n <= 0:
            return []
        return list(self._windows)[-n:]

    def clip(self, seconds: float) -> np.ndarray:
        """The last `seconds` of audio as one array (empty if nothing held)."""
        n = math.ceil(min(seconds, CLIP_MAX_SECONDS) / self.window_seconds)
        windows = self.last(n)
        return np.concatenate(windows) if windows else np.zeros(0, dtype=np.float32)

    def __len__(self) -> int:
        return len(self._windows)


class Recorder:
    def __init__(self, config: dict, buffer: RollingBuffer | None = None):
        rec = config.get("recording", {}) or {}
        self.enabled = bool(rec.get("enabled", False))
        self.dir = Path(rec.get("dir", "recordings"))
        self.max_files = int(rec.get("max_files", 50))
        pre_seconds = float(rec.get("pre_seconds", 5))
        post_seconds = float(rec.get("post_seconds", 10))

        self.sample_rate = int(config["audio"]["sample_rate"])
        window_seconds = float(config["audio"]["window_seconds"])

        self._pre_windows = max(1, math.ceil(pre_seconds / window_seconds))
        # Shared with clip attachments (monitor.run passes one in); standalone
        # use (tests, replay) gets its own.
        self.buffer = buffer if buffer is not None else RollingBuffer(config)
        self._post_target = max(1, math.ceil(post_seconds / window_seconds))

        # A capture in progress is a list of windows; None means idle. `_armed`
        # gates the *leading edge*: one capture per detection event, re-armed
        # only after confirmation drops again — so a sustained alarm writes one
        # file, not one per window while the confirm history stays saturated.
        self._capturing: list[np.ndarray] | None = None
        self._capture_target = 0
        self._armed = True

        if self.enabled:
            logger.info(
                "Event recorder on → %s (pre %.0fs / post %.0fs, keep %d)",
                self.dir, pre_seconds, post_seconds, self.max_files,
            )

    def feed(self, window: np.ndarray, confirmed: bool) -> None:
        """Call once per processed audio window, with the detector's confirmed bool.

        Also appends the window to the shared rolling buffer (a no-op when no
        feature needs it), so callers feed every window here exactly once.
        """
        if not self.enabled:
            self.buffer.append(window)
            return

        if self._capturing is not None:
            self._capturing.append(window.copy())
            if len(self._capturing) >= self._capture_target:
                self._flush("hit")

        if confirmed:
            if self._armed and self._capturing is None:
                # pre-buffer holds the windows *before* this one; add this one
                # (the trigger window) explicitly, then run for post_target more.
                self._capturing = self.buffer.last(self._pre_windows) + [window.copy()]
                self._capture_target = len(self._capturing) + self._post_target
                self._armed = False
        else:
            self._armed = True

        self.buffer.append(window)

    def record_nearmiss(self, episode_windows: int, lead_seconds: float = 1.0) -> None:
        """Write the buffered near-miss burst (plus `lead_seconds` before it)
        as `...-nearmiss.wav`. Independent of any hit capture in progress."""
        if not self.enabled:
            return
        lead = math.ceil(lead_seconds / self.buffer.window_seconds)
        self._write_event(self.buffer.last(episode_windows + lead), "nearmiss")

    def _flush(self, label: str) -> None:
        windows, self._capturing = self._capturing, None
        self._write_event(windows, label)

    def _write_event(self, windows: list[np.ndarray] | None, label: str) -> None:
        if not windows:
            return
        audio = np.concatenate(windows)
        stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
        path = self.dir / f"{stamp}-{label}.wav"
        # Two events inside the same second would otherwise overwrite; keep the
        # documented name for the common case, disambiguate only on collision.
        n = 2
        while path.exists():
            path = self.dir / f"{stamp}-{label}-{n}.wav"
            n += 1
        try:
            # Room audio is private: owner-only dir and files. chmod covers a
            # dir that pre-dates this (mkdir's mode only applies on creation).
            self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(self.dir, 0o700)
            self._write_wav(path, audio)
            self._prune()
            logger.info("Recorded %s (%.1fs)", path, len(audio) / self.sample_rate)
        except OSError as e:
            logger.error("Failed to write recording %s: %s", path, e)

    def _write_wav(self, path: Path, audio: np.ndarray) -> None:
        # Created 0600 from the start (not chmod'ed after) so the clip is never
        # briefly world-readable; O_EXCL also refuses to clobber an existing file.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(wav_bytes(audio, self.sample_rate))

    def _prune(self) -> None:
        files = sorted(self.dir.glob("*.wav"))
        for old in files[:-self.max_files] if self.max_files > 0 else files[:-1]:
            try:
                old.unlink()
            except OSError:
                pass
