import logging
from collections import deque
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class WindowMetrics:
    """Per-window detector output, for the live dashboard and offline replay.

    `confirmed` is exactly what `process_window` returns for the same window, so
    callers that only need the bool can keep using the wrapper.
    """

    ratio: float          # fraction of spectral energy in the alarm band (0-1)
    dominant_hz: float     # peak-energy frequency in the whole window
    hit: bool              # this window alone is over threshold
    confirm_hits: int      # hits currently in the confirmation history
    confirm_len: int       # windows currently in the history (<= confirm_out_of)
    confirm_needed: int    # confirm_windows (hits needed to fire)
    confirm_out_of: int    # confirm_out_of (history size)
    confirmed: bool        # alarm pattern confirmed this window
    # Near-miss (Batch 2): True on the one window where an unconfirmed burst
    # of >= ambiguous_windows hits has fully left the history.
    ambiguous: bool = False
    episode_windows: int = 0  # length of that burst, first hit → now (when ambiguous)


class SmokeDetector:
    def __init__(self, config, testing: bool = False):
        det = config["detection"]
        aud = config["audio"]

        self.sample_rate = aud["sample_rate"]
        self.freq_low = det["freq_low_hz"]
        self.freq_high = det["freq_high_hz"]
        self.energy_threshold = det["energy_ratio_threshold"]
        self.confirm_windows = det["confirm_windows"]
        self.confirm_out_of = det["confirm_out_of"]
        self.testing = testing

        # Near-miss threshold; 0 (or absent) = off. Must stay below the
        # confirm threshold, or every near-miss would be an alarm instead.
        self.ambiguous_windows = int(det.get("ambiguous_windows", 0) or 0)
        if self.ambiguous_windows and not 0 < self.ambiguous_windows < self.confirm_windows:
            raise ValueError(
                f"[detection] ambiguous_windows ({self.ambiguous_windows}) must be "
                f"between 1 and confirm_windows - 1 ({self.confirm_windows - 1}), or 0 to disable"
            )

        self._history = deque(maxlen=self.confirm_out_of)
        # Current "episode": from the first hit until the history is all
        # misses again. None = no episode in progress.
        self._episode_len: int | None = None
        self._episode_peak = 0
        self._episode_confirmed = False

    def process_window(self, samples: np.ndarray) -> bool:
        """Feed one audio window; returns True if alarm pattern confirmed.

        Thin wrapper over `analyze_window` — kept so callers that only need the
        bool (the live monitor loop) are unaffected by the richer return type.
        """
        return self.analyze_window(samples).confirmed

    def analyze_window(self, samples: np.ndarray) -> WindowMetrics:
        """Feed one audio window; return the full per-window metrics.

        Stateful: like `process_window` this advances the confirmation history,
        so call it exactly once per window (never alongside `process_window`).
        """
        freqs, power = self._spectrum(samples)
        total_energy = float(np.sum(power))
        if total_energy == 0.0:
            ratio = 0.0
            dominant_hz = 0.0
        else:
            band_mask = (freqs >= self.freq_low) & (freqs <= self.freq_high)
            ratio = float(np.sum(power[band_mask]) / total_energy)
            # Ignore DC / sub-audible rumble when picking the dominant tone —
            # otherwise a quiet room reports 0 Hz, which is useless for tuning.
            audible = power.copy()
            audible[freqs < 100.0] = 0.0
            dominant_hz = float(freqs[int(np.argmax(audible))]) if np.any(audible) else 0.0

        hit = ratio >= self.energy_threshold

        if self.testing:
            logger.debug(
                "band ratio=%.3f threshold=%.3f hit=%s (testing: fires on single hit)",
                ratio, self.energy_threshold, hit,
            )
            # Testing mode fires on a single hit and keeps no history.
            return WindowMetrics(
                ratio=ratio, dominant_hz=dominant_hz, hit=hit,
                confirm_hits=0, confirm_len=0,
                confirm_needed=self.confirm_windows, confirm_out_of=self.confirm_out_of,
                confirmed=hit,
            )

        self._history.append(hit)
        hits = sum(self._history)
        # No "history must be full" condition (D-9): confirm_windows hits are
        # the same evidence whether 6 or 16 windows have been seen, and the
        # old condition made the first confirm_out_of windows (8 s) blind.
        confirmed = hits >= self.confirm_windows
        ambiguous, episode_windows = self._track_episode(hit, hits, confirmed)
        logger.debug(
            "band ratio=%.3f threshold=%.3f hit=%s | confirm %d/%d hits (need %d/%d)",
            ratio, self.energy_threshold, hit,
            hits, len(self._history), self.confirm_windows, self.confirm_out_of,
        )
        return WindowMetrics(
            ratio=ratio, dominant_hz=dominant_hz, hit=hit,
            confirm_hits=hits, confirm_len=len(self._history),
            confirm_needed=self.confirm_windows, confirm_out_of=self.confirm_out_of,
            confirmed=confirmed, ambiguous=ambiguous, episode_windows=episode_windows,
        )

    def _track_episode(self, hit: bool, hits: int, confirmed: bool) -> tuple[bool, int]:
        """Advance the episode state; return (ambiguous, episode_windows).

        An episode ends when the last hit leaves the history (hits == 0). It's
        a near-miss if it peaked at >= ambiguous_windows hits but never
        confirmed. Judging at the *end* (not the moment it reaches 3 hits)
        is what makes it "never confirmed", at the cost of reporting it up
        to confirm_out_of windows (8 s) after the last beep.
        """
        if self._episode_len is None:
            if not hit:
                return False, 0
            self._episode_len, self._episode_peak, self._episode_confirmed = 0, 0, False
        self._episode_len += 1
        self._episode_peak = max(self._episode_peak, hits)
        self._episode_confirmed |= confirmed
        if hits:
            return False, 0
        length, self._episode_len = self._episode_len, None
        ambiguous = (self.ambiguous_windows > 0
                     and self._episode_peak >= self.ambiguous_windows
                     and not self._episode_confirmed)
        return ambiguous, (length if ambiguous else 0)

    def _spectrum(self, samples: np.ndarray):
        """Return (freqs, power spectrum) for one Hann-windowed audio window."""
        windowed = samples * np.hanning(len(samples))
        spectrum = np.abs(np.fft.rfft(windowed))
        freqs = np.fft.rfftfreq(len(samples), d=1.0 / self.sample_rate)
        return freqs, spectrum**2
