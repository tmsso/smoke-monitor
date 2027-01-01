import logging
from collections import deque
from dataclasses import dataclass

import numpy as np

from cadence import CadenceTracker

logger = logging.getLogger(__name__)


# Longest hit/miss pattern kept per episode (60 s of 0.5 s windows), so a
# long alarm can't grow the log line without bound.
PATTERN_MAX = 120


@dataclass
class Episode:
    """One burst of alarm-band sound: from the first hit until the history is
    all misses again. Filled in live; complete once `WindowMetrics.ended`."""

    windows: int = 0         # length so far, including the trailing misses
    sound_windows: int = 0   # first hit → latest hit: how long it was heard
    hits: int = 0            # total hits
    peak_hits: int = 0       # most hits in the history at once
    peak_ratio: float = 0.0
    peak_hz: float = 0.0     # strongest in-band frequency at the peak ratio
    confirmed: bool = False
    t3: bool = False         # a three-beep group was recognised during it
    pattern: str = ""        # one char per window: X = hit, . = miss

    def add(self, hit: bool, hits: int, ratio: float, hz: float) -> None:
        self.windows += 1
        if len(self.pattern) < PATTERN_MAX:
            self.pattern += "X" if hit else "."
        if hit:
            self.hits += 1
            self.sound_windows = self.windows
            if ratio > self.peak_ratio:
                self.peak_ratio, self.peak_hz = ratio, hz
        self.peak_hits = max(self.peak_hits, hits)

    def describe(self) -> str:
        return (f"{self.hits} hits in {self.sound_windows} windows, "
                f"peak strength {self.peak_ratio:.0%} at {self.peak_hz:.0f} Hz, "
                f"three-beep pattern: {'yes' if self.t3 else 'no'}")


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
    band_hz: float = 0.0      # strongest frequency inside the alarm band
    episode: Episode | None = None  # the burst this window belongs to, if any
    ended: bool = False       # this window closed `episode`
    # Enough hits for an alarm, before the three-beep check. Equals
    # `confirmed` unless require_t3 is on.
    candidate: bool = False
    # require_t3 only: True on the one window where a candidate burst is given
    # up on as "no three-beep pattern" → a "possible alarm" notice.
    possible: bool = False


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

        # Second stage: also require the three-beep pattern. The pattern is
        # tracked even when off, so the log shows what it would have said.
        self.require_t3 = bool(det.get("require_t3", False))
        self._cadence = CadenceTracker(self.sample_rate, aud["window_seconds"],
                                       self.freq_low, self.freq_high, self.energy_threshold)
        # Windows since this burst first had enough hits; None = not yet, or not
        # in a burst.
        self._undecided: int | None = None
        self._possible_sent = False

        self._history = deque(maxlen=self.confirm_out_of)
        self._episode: Episode | None = None  # None = no burst in progress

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
            band_hz = 0.0
        else:
            band_mask = (freqs >= self.freq_low) & (freqs <= self.freq_high)
            ratio = float(np.sum(power[band_mask]) / total_energy)
            band_hz = float(freqs[band_mask][int(np.argmax(power[band_mask]))]) if np.any(band_mask) else 0.0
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
                confirmed=hit, candidate=hit, band_hz=band_hz,
            )

        self._history.append(hit)
        hits = sum(self._history)
        # No "history must be full" condition (D-9): confirm_windows hits are
        # the same evidence whether 6 or 16 windows have been seen, and the
        # old condition made the first confirm_out_of windows (8 s) blind.
        candidate = hits >= self.confirm_windows
        self._cadence.feed(samples)
        episode, ended = self._track_episode(hit, hits, ratio, band_hz)
        # Latched for the whole burst: once it has beeped like an alarm, noise
        # later in the same burst can't talk us out of it.
        if episode is not None and not episode.t3 and hits:
            episode.t3 = self._cadence.matches()
        confirmed = candidate and (not self.require_t3 or episode.t3)
        if confirmed:
            episode.confirmed = True
        possible = self._track_possible(candidate, episode, ended)
        ambiguous = (ended and self.ambiguous_windows > 0
                     and self.ambiguous_windows <= episode.peak_hits < self.confirm_windows)
        logger.debug(
            "band ratio=%.3f threshold=%.3f hit=%s | confirm %d/%d hits (need %d/%d)",
            ratio, self.energy_threshold, hit,
            hits, len(self._history), self.confirm_windows, self.confirm_out_of,
        )
        return WindowMetrics(
            ratio=ratio, dominant_hz=dominant_hz, hit=hit,
            confirm_hits=hits, confirm_len=len(self._history),
            confirm_needed=self.confirm_windows, confirm_out_of=self.confirm_out_of,
            confirmed=confirmed, ambiguous=ambiguous,
            episode_windows=episode.windows if ambiguous else 0,
            band_hz=band_hz, episode=episode, ended=ended,
            candidate=candidate, possible=possible,
        )

    def _track_possible(self, candidate: bool, episode: Episode | None, ended: bool) -> bool:
        """True once per burst that had enough hits but no three-beep pattern.

        Waits confirm_out_of windows (8 s) from the first crossing, because a
        real T3 crosses mid-group, before its pattern can be recognised; or
        until the burst ends, if that's sooner.
        """
        if not self.require_t3 or episode is None:
            return False
        if candidate and self._undecided is None:
            self._undecided = 0
        elif self._undecided is not None:
            self._undecided += 1
        fire = (self._undecided is not None and not self._possible_sent and not episode.t3
                and (ended or self._undecided >= self.confirm_out_of))
        self._possible_sent |= fire
        if ended:
            self._undecided, self._possible_sent = None, False
        return fire

    def _track_episode(self, hit: bool, hits: int,
                       ratio: float, hz: float) -> tuple[Episode | None, bool]:
        """Advance the current burst; return (episode, ended).

        A burst ends when its last hit leaves the history (hits == 0), so the
        end is reported confirm_out_of windows (8 s) after the last sound.
        Judging near-misses there is what makes "never confirmed" certain.
        """
        if self._episode is None:
            if not hit:
                return None, False
            self._episode = Episode()
        episode = self._episode
        episode.add(hit, hits, ratio, hz)
        if hits:
            return episode, False
        self._episode = None
        return episode, True

    def _spectrum(self, samples: np.ndarray):
        """Return (freqs, power spectrum) for one Hann-windowed audio window."""
        windowed = samples * np.hanning(len(samples))
        spectrum = np.abs(np.fft.rfft(windowed))
        freqs = np.fft.rfftfreq(len(samples), d=1.0 / self.sample_rate)
        return freqs, spectrum**2
