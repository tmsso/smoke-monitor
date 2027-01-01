"""Three-beep (T3) pattern check on 0.1 s slices of audio.

T3 is the standard smoke-alarm cadence: 3 beeps of 0.5 s with 0.5 s gaps, then
a 1.5 s pause. The detector's 0.5 s windows are too coarse to see it: when the
beeps straddle window edges, every window in a group is a hit, which looks
just like a steady tone. Slicing each window into 0.1 s frames resolves it.
"""
from collections import deque

import numpy as np

FRAME_SECONDS = 0.1
# One 4 s cycle plus a whole group and its pauses always fits in 10 s, so a
# regular T3 alarm matches at some point whatever its phase.
SPAN_SECONDS = 10.0
# Accepted durations (s). Wide on purpose: room echo lengthens beeps and
# shortens gaps, and alarms vary.
BEEP_RANGE = (0.2, 1.0)
GROUP_PAUSE = 1.0  # silence this long ends a group; anything shorter is a gap
# A frame counts as "on" only within 10 dB of the loudest recent frame.
# Otherwise echo after a beep, still purely in-band, would fill the gaps.
MIN_REL_ENERGY = 0.1


class CadenceTracker:
    def __init__(self, sample_rate: int, window_seconds: float, freq_low: float,
                 freq_high: float, threshold: float):
        self._rate, self._low, self._high = sample_rate, freq_low, freq_high
        self._threshold = threshold
        self._per_window = max(1, round(window_seconds / FRAME_SECONDS))
        self._frame_s = window_seconds / self._per_window
        # (energy ratio, in-band energy) per frame
        self._frames = deque(maxlen=round(SPAN_SECONDS / self._frame_s))

    def feed(self, window: np.ndarray) -> None:
        for frame in np.array_split(window, self._per_window):
            power = np.abs(np.fft.rfft(frame * np.hanning(len(frame)))) ** 2
            freqs = np.fft.rfftfreq(len(frame), d=1.0 / self._rate)
            total = float(power.sum())
            band = float(power[(freqs >= self._low) & (freqs <= self._high)].sum())
            self._frames.append((band / total if total else 0.0, band))

    def matches(self) -> bool:
        """True if the last 10 s contain a complete group of exactly three
        beeps with a pause on both sides."""
        loudest = max((e for _, e in self._frames), default=0.0)
        if loudest == 0.0:
            return False
        on = [r >= self._threshold and e >= MIN_REL_ENERGY * loudest for r, e in self._frames]
        runs = _runs(on)
        pause = GROUP_PAUSE / self._frame_s - 1e-6
        lo, hi = (d / self._frame_s for d in BEEP_RANGE)
        group: list[int] | None = None  # None until a pause has been seen
        for is_on, length in runs:
            if is_on:
                if group is not None:
                    group.append(length)
            elif length >= pause:
                if group and len(group) == 3 and all(lo - 1e-6 <= n <= hi + 1e-6 for n in group):
                    return True
                group = []
        return False


def _runs(on: list[bool]) -> list[tuple[bool, int]]:
    """Run-length encode, first smoothing out single-frame dropouts and blips."""
    on = list(on)
    for value in (False, True):  # fill one-frame holes, then drop one-frame blips
        for i in range(1, len(on) - 1):
            if on[i] == value and on[i - 1] != value and on[i + 1] != value:
                on[i] = not value
    runs: list[tuple[bool, int]] = []
    for v in on:
        if runs and runs[-1][0] == v:
            runs[-1] = (v, runs[-1][1] + 1)
        else:
            runs.append((v, 1))
    return runs
