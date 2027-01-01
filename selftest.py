"""Self-test reminder: ask the owner to press the alarm's test button, then
report whether the monitor heard it. The only check that covers the whole
chain: alarm → room → mic → detector → phone."""
import logging
import threading
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

WINDOW_MINUTES = 10
SATURDAY = 5


def parse_schedule(notification: dict) -> tuple[int, int, int] | None:
    """(interval_months, hour, minute), or None if off. Raises ValueError on
    bad settings, so a typo is a startup error and not a silent "off"."""
    interval = notification.get("self_test_interval_months", 0)
    if interval == 0:
        return None
    if interval not in (1, 2, 3, 4, 6, 12):
        raise ValueError("[notification] self_test_interval_months must be 0 (off), "
                         f"1, 2, 3, 4, 6 or 12, not {interval!r}")
    text = str(notification.get("self_test_time", "11:00"))
    try:
        at = datetime.strptime(text, "%H:%M")
    except ValueError:
        raise ValueError(f"[notification] self_test_time must be HH:MM, not {text!r}") from None
    return interval, at.hour, at.minute


def next_self_test(now: datetime, interval: int, hour: int, minute: int) -> datetime:
    """First Saturday of the next due month, strictly after `now`.

    Derived from the calendar alone (every 2 months = Jan, Mar, May, …), so it
    survives restarts without a state file: the service's sandbox only lets
    it write recordings.
    """
    year, month = now.year, now.month
    while True:
        if (month - 1) % interval == 0:
            first = datetime(year, month, 1, hour, minute)
            due = first + timedelta(days=(SATURDAY - first.weekday()) % 7)
            if due > now:
                return due
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


class SelfTest:
    """Collects what the detector heard while a test is open. `observe` runs
    on the audio thread, the rest on the self-test thread."""

    def __init__(self):
        self._lock = threading.Lock()
        self._open = False
        self.heard = threading.Event()
        self._reset()

    def _reset(self):
        self._best = (0.0, 0.0)  # (ratio, Hz) of the strongest window
        self._episode = None
        self.heard.clear()

    def open(self) -> None:
        with self._lock:
            self._reset()
            self._open = True

    def observe(self, metrics) -> None:
        if not self._open:  # unlocked fast path: this runs for every window
            return
        with self._lock:
            if metrics.ratio > self._best[0]:
                self._best = (metrics.ratio, metrics.band_hz)
            if metrics.candidate and self._episode is None:
                self._episode = metrics.episode
                self.heard.set()

    def close(self) -> dict:
        """End the test; return the result as Notifier.send kwargs."""
        with self._lock:
            self._open = False
            episode, (ratio, hz) = self._episode, self._best
        if episode is not None:
            return {"title": "Self-test passed",
                    "message": f"Heard the alarm: {episode.describe()}.",
                    "tags": "white_check_mark", "priority": "default", "kind": "self_test"}
        return {"title": "Self-test: alarm NOT heard",
                "message": f"No alarm was detected in {WINDOW_MINUTES} minutes "
                           f"(strongest: {ratio:.0%} at {hz:.0f} Hz). If you pressed the "
                           "button, the monitor would miss a real alarm: check the mic and "
                           "the alarm. If you didn't, press it now: you should get the "
                           "smoke alert.",
                "tags": "x,warning", "priority": "high", "kind": "self_test_failed"}


REMINDER = {
    "title": "Time to test the smoke alarm",
    "message": f"Hold the alarm's test button for about 10 seconds within {WINDOW_MINUTES} "
               "minutes. You should get the usual urgent smoke alert, then a self-test result.",
    "tags": "alarm_clock", "priority": "default", "kind": "self_test",
}
# After the first detection, listen on for the rest of the beeps, so the
# result describes the whole test and comes after the smoke alert.
SETTLE_SECONDS = 20


def run_self_test(test: SelfTest, send, wait) -> None:
    """One reminder → listen → result round. `wait(seconds)` returns True if
    the monitor is stopping."""
    logger.info("Self-test: reminder sent, listening for %d min", WINDOW_MINUTES)
    test.open()
    send(**REMINDER)
    waited = 0
    while waited < WINDOW_MINUTES * 60 and not test.heard.is_set():
        if wait(1):
            return
        waited += 1
    if test.heard.is_set() and wait(SETTLE_SECONDS):
        return
    result = test.close()
    logger.info("%s: %s", result["title"], result["message"])
    send(**result)
