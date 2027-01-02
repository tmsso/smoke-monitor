"""Self-test: for a week every two months (configurable), remind the owner
daily to press the alarm's test button, until the monitor has heard it once.
The only check that covers the whole chain: alarm → room → mic → detector →
phone."""
import logging
import os
import queue
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

# A reminder later than this (laptop was suspended) waits for the next day.
MAX_LATE = timedelta(hours=1)
SATURDAY = 5


@dataclass(frozen=True)
class Schedule:
    interval: int = 2    # months
    hour: int = 11
    minute: int = 0
    days: int = 7        # how long a test period lasts
    # An alarm sound this long counts as a test. Shorter could be a squeak (the
    # 2026-12-30 false alarm was under ~8 s); longer could be a real alarm.
    min_seconds: float = 10
    max_seconds: float = 60

    @property
    def window(self) -> timedelta:
        return timedelta(days=self.days)


def _number(notification: dict, key: str, default, low, high, kinds=(int, float)):
    value = notification.get(key, default)
    if isinstance(value, bool) or not isinstance(value, kinds) or not low <= value <= high:
        raise ValueError(f"[notification] {key} must be a "
                         f"{'whole ' if kinds is int else ''}number from {low} to {high}, "
                         f"not {value!r}")
    return value


def parse_schedule(notification: dict) -> Schedule | None:
    """The self-test settings, or None if off. Raises ValueError on bad ones,
    so a typo is a startup error and not a silent "off"."""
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
    # 21 days at most keeps a period inside its month (see current_period).
    days = _number(notification, "self_test_days", 7, 1, 21, int)
    shortest = _number(notification, "self_test_min_seconds", 10, 3, 60)
    longest = _number(notification, "self_test_max_seconds", 60, 10, 300)
    if longest < shortest + 10:
        raise ValueError("[notification] self_test_max_seconds must be at least 10 more than "
                         "self_test_min_seconds")
    return Schedule(interval, at.hour, at.minute, days, shortest, longest)


def _first_saturday(year: int, month: int, hour: int, minute: int) -> datetime:
    first = datetime(year, month, 1, hour, minute)
    return first + timedelta(days=(SATURDAY - first.weekday()) % 7)


def next_self_test(now: datetime, schedule: Schedule) -> datetime:
    """Start of the next test period, strictly after `now`: the first Saturday
    of the next due month (every 2 months = Jan, Mar, May, …)."""
    year, month = now.year, now.month
    while True:
        if (month - 1) % schedule.interval == 0:
            due = _first_saturday(year, month, schedule.hour, schedule.minute)
            if due > now:
                return due
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


def current_period(now: datetime, schedule: Schedule) -> datetime | None:
    """Start of the test period `now` falls in, or None. From the calendar
    alone, so a restart midway carries on. (First Saturday + 21 days is at
    most the 28th, so a period never reaches into another month.)"""
    if (now.month - 1) % schedule.interval:
        return None
    start = _first_saturday(now.year, now.month, schedule.hour, schedule.minute)
    return start if start <= now < start + schedule.window else None


def reminder(schedule: Schedule, end: datetime) -> dict:
    hold = min(schedule.min_seconds + 5, schedule.max_seconds)
    return {"title": "Time to test the smoke alarm",
            "message": f"Any time until {end:%Y-%m-%d %H:%M}, hold the alarm's test button for "
                       f"about {hold:g} seconds. You should get the usual urgent smoke alert. "
                       "If you don't, the monitor would miss a real alarm. You'll be reminded "
                       "daily until a test is heard.",
            "tags": "alarm_clock", "priority": "default", "kind": "self_test"}


NOT_TESTED = {
    "title": "Self-test: alarm NOT heard",
    "message": "The test period is over and no test was heard. If you did press the button, "
               "the monitor would miss a real alarm: check the mic and the alarm. If you "
               "didn't, please press it: you should get the urgent smoke alert.",
    "tags": "x,warning", "priority": "high", "kind": "self_test_failed",
}


class SelfTest:
    """Books alarm sounds heard during a test period as tests. It only watches:
    the real alert has always gone out already, test period or not.

    `observe` runs on the audio thread and only queues; `tick` runs on the
    self-test thread and does the rest, including the file write.
    """

    def __init__(self, schedule: Schedule, window_seconds: float, passed_file: Path):
        self._schedule = schedule
        self._window_seconds = window_seconds
        # Remembers a pass across restarts. Lives in recordings/, the only
        # place the service's sandbox can write.
        self._passed_file = passed_file
        self._bursts: queue.SimpleQueue = queue.SimpleQueue()
        self._started = False
        self._period: datetime | None = None
        self._passed = False
        self._slot: datetime | None = None  # latest daily reminder time handled

    def observe(self, metrics) -> None:
        if metrics.ended and metrics.episode.peak_hits >= metrics.confirm_needed:
            self._bursts.put(metrics.episode)

    def tick(self, now: datetime) -> list[dict]:
        """Call every few seconds; returns notifications as send() kwargs."""
        notes = []
        # Sounds first: one that ended just before the period closed still counts.
        while not self._bursts.empty():
            episode = self._bursts.get()
            if self._period is not None and not self._passed:
                notes.append(self._judge(episode))
        period = current_period(now, self._schedule)
        if period != self._period or not self._started:
            if self._period is not None and not self._passed:
                logger.warning("Self-test period over: no test heard")
                notes.append(NOT_TESTED)
            self._enter(period, now)
        if period is not None:
            slot = period + timedelta(days=(now - period).days)
            if slot != self._slot:
                self._slot = slot
                if not self._passed and now - slot <= MAX_LATE:
                    logger.info("Self-test reminder sent")
                    notes.append(reminder(self._schedule, period + self._schedule.window))
        return notes

    def _enter(self, period: datetime | None, now: datetime) -> None:
        first_tick, self._started = not self._started, True
        self._period = period
        self._passed = period is not None and self._read_passed() == period
        if period is None:
            logger.info("Next self-test period starts: %s",
                        next_self_test(now, self._schedule).strftime("%Y-%m-%d %H:%M"))
            return
        logger.info("Self-test period until %s: %s",
                    (period + self._schedule.window).strftime("%Y-%m-%d %H:%M"),
                    "already passed" if self._passed else "waiting for a test")
        if first_tick:
            # Started midway: today's reminder may have gone out before the
            # restart, so wait for the next one.
            self._slot = period + timedelta(days=(now - period).days)

    def _judge(self, episode) -> dict:
        seconds = episode.sound_windows * self._window_seconds
        low, high = self._schedule.min_seconds, self._schedule.max_seconds
        if low <= seconds <= high:
            self._passed = True
            self._write_passed()
            logger.info("Self-test passed: %s", episode.describe())
            return {"title": "Self-test passed",
                    "message": f"Heard the alarm for {seconds:.0f} s: {episode.describe()}. "
                               "No more reminders this time. If nobody pressed the test "
                               "button, treat it as a real alarm.",
                    "tags": "white_check_mark", "priority": "default", "kind": "self_test"}
        why = (f"shorter than {low:g} s. If that was your test, hold the button longer"
               if seconds < low else
               f"longer than {high:g} s. If that was your test, the alarm was heard, but "
               "please repeat it with a shorter press")
        logger.info("Alarm sound of %.1fs not counted as a self-test", seconds)
        return {"title": "Not counted as a self-test",
                "message": f"The alarm sound lasted {seconds:.0f} s, {why}. If nobody pressed "
                           "the test button, treat it as a real alarm.",
                "tags": "warning", "priority": "default", "kind": "self_test"}

    def _read_passed(self) -> datetime | None:
        try:
            return datetime.fromisoformat(self._passed_file.read_text().strip())
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            logger.warning("Ignoring unreadable self-test record: %s", e)
            return None

    def _write_passed(self) -> None:
        try:
            self._passed_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = self._passed_file.with_suffix(".tmp")
            tmp.write_text(self._period.isoformat())
            os.replace(tmp, self._passed_file)
        except OSError as e:
            logger.warning("Could not save the self-test result (a restart this period "
                           "will ask again): %s", e)
