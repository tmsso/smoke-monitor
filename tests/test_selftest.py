"""Self-test week: schedule, reminders, what counts, alarms never muted."""
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import monitor  # noqa: E402
import selftest  # noqa: E402
from detector import SmokeDetector  # noqa: E402
from monitor import load_config  # noqa: E402
from selftest import (  # noqa: E402
    NOT_TESTED, Schedule, SelfTest, current_period, next_self_test, parse_schedule,
)
from tone import build_t3  # noqa: E402

CONFIG = load_config(str(ROOT / "config.toml"), local=False)
WIN = 8000


def test_shipped_schedule_is_every_two_months():
    assert parse_schedule(CONFIG["notification"]) == Schedule(2, 11, 0, 7, 10, 60)


@pytest.mark.parametrize("now, expected", [
    (datetime(2027, 1, 1, 20, 0), datetime(2027, 1, 2, 11, 0)),
    (datetime(2027, 1, 2, 11, 0), datetime(2027, 3, 6, 11, 0)),   # strictly after
    (datetime(2027, 2, 10), datetime(2027, 3, 6, 11, 0)),
    (datetime(2027, 11, 20), datetime(2028, 1, 1, 11, 0)),        # over new year
])
def test_next_date(now, expected):
    due = next_self_test(now, Schedule())
    assert due == expected and due.weekday() == 5


def test_one_year_has_six_tests_and_restarts_dont_shift_them():
    now, seen = datetime(2026, 12, 31), []
    while (now := next_self_test(now, Schedule())).year == 2027:
        seen.append(now.month)
    assert seen == [1, 3, 5, 7, 9, 11]


def test_absent_or_zero_is_off_and_bad_values_fail():
    assert parse_schedule({}) is None
    assert parse_schedule({"self_test_interval_months": 0}) is None
    for bad in ({"self_test_interval_months": 5}, {"self_test_interval_months": -1},
                {"self_test_interval_months": 2, "self_test_time": "25:00"},
                {"self_test_interval_months": 2, "self_test_days": 0},
                {"self_test_interval_months": 2, "self_test_days": 2.5},
                {"self_test_interval_months": 2, "self_test_days": 22},
                {"self_test_interval_months": 2, "self_test_min_seconds": "10"},
                {"self_test_interval_months": 2, "self_test_max_seconds": 301},
                {"self_test_interval_months": 2, "self_test_min_seconds": 55}):
        with pytest.raises(ValueError, match="self_test"):
            parse_schedule(bad)


REMINDER = "Time to test the smoke alarm"
WEEK = datetime(2027, 1, 2, 11, 0)
DAY = timedelta(days=1)


def _selftest(tmp_path, schedule=Schedule()):
    return SelfTest(schedule, 0.5, tmp_path / "rec" / "passed.txt")


def _play(test, signal):
    """Run audio (plus 10 s of silence, so the burst ends) through a real detector."""
    det = SmokeDetector(CONFIG)
    x = np.concatenate([signal, np.zeros(10 * 16000)]).astype(np.float32)
    for i in range(len(x) // WIN):
        test.observe(det.analyze_window(x[i * WIN:(i + 1) * WIN]))


def _titles(notes):
    return [n["title"] for n in notes]


def _run_days(test, start, end):
    """Tick every 10 minutes; return [(time, title)]."""
    out, now = [], start
    while now <= end:
        out += [(now, t) for t in _titles(test.tick(now))]
        now += timedelta(minutes=10)
    return out


@pytest.mark.parametrize("now, week", [
    (WEEK - timedelta(seconds=1), None),
    (WEEK, WEEK),
    (WEEK + 7 * DAY - timedelta(seconds=1), WEEK),
    (WEEK + 7 * DAY, None),
    (datetime(2027, 2, 6, 12, 0), None),
])
def test_week_boundaries(now, week):
    assert current_period(now, Schedule()) == week


def test_untested_week_reminds_daily_then_reports(tmp_path):
    log = _run_days(_selftest(tmp_path), WEEK - DAY, WEEK + 20 * DAY)
    assert log == ([(WEEK + i * DAY, REMINDER) for i in range(7)]
                   + [(WEEK + 7 * DAY, NOT_TESTED["title"])])


def test_pressing_the_button_passes_and_stops_reminders(tmp_path):
    test = _selftest(tmp_path)
    _run_days(test, WEEK - DAY, WEEK + 2 * DAY)
    _play(test, build_t3(3200, 15, 16000))
    now = WEEK + 2 * DAY + timedelta(hours=7)
    notes = test.tick(now)
    assert _titles(notes) == ["Self-test passed"] and "3200 Hz" in notes[0]["message"]
    assert _run_days(test, now, WEEK + 20 * DAY) == []
    # a restart the same week remembers the pass; the next week asks again
    again = _selftest(tmp_path)
    assert _run_days(again, now, WEEK + 20 * DAY) == []
    march = datetime(2027, 3, 6, 11, 0)
    assert _run_days(again, march - DAY, march) == [(march, REMINDER)]


@pytest.mark.parametrize("seconds, why", [(6, "shorter"), (75, "longer")])
def test_too_short_or_too_long_does_not_count(tmp_path, seconds, why):
    test = _selftest(tmp_path)
    test.tick(WEEK)
    _play(test, build_t3(3200, seconds, 16000))
    notes = test.tick(WEEK + timedelta(hours=1))
    assert _titles(notes) == ["Not counted as a self-test"] and why in notes[0]["message"]
    assert _titles(test.tick(WEEK + DAY)) == [REMINDER]


def test_custom_length_and_limits(tmp_path):
    schedule = parse_schedule({"self_test_interval_months": 1, "self_test_time": "18:30",
                               "self_test_days": 3, "self_test_min_seconds": 5,
                               "self_test_max_seconds": 20})
    start = datetime(2027, 2, 6, 18, 30)
    log = _run_days(_selftest(tmp_path, schedule), start - DAY, start + 10 * DAY)
    assert log == [(start + i * DAY, REMINDER) for i in range(3)] + [
        (start + 3 * DAY, NOT_TESTED["title"])]
    test = _selftest(tmp_path, schedule)
    test.tick(start - DAY)
    (note,) = test.tick(start)
    assert "about 10 seconds" in note["message"] and "2027-02-09 18:30" in note["message"]
    _play(test, build_t3(3200, 30, 16000))
    _play(test, build_t3(3200, 7, 16000))
    assert _titles(test.tick(start + timedelta(hours=1))) == ["Not counted as a self-test",
                                                              "Self-test passed"]


def test_sound_outside_the_week_is_ignored(tmp_path):
    test = _selftest(tmp_path)
    test.tick(WEEK - DAY)
    _play(test, build_t3(3200, 15, 16000))
    assert test.tick(WEEK - DAY + timedelta(minutes=1)) == []
    assert _titles(test.tick(WEEK)) == [REMINDER]


def test_restart_mid_week_waits_for_the_next_reminder(tmp_path):
    test = _selftest(tmp_path)
    assert test.tick(WEEK + timedelta(minutes=5)) == []
    assert _titles(test.tick(WEEK + DAY)) == [REMINDER]


def test_reminder_missed_in_suspend_is_skipped(tmp_path):
    test = _selftest(tmp_path)
    test.tick(WEEK)
    assert test.tick(WEEK + DAY + timedelta(hours=16)) == []
    assert _titles(test.tick(WEEK + 2 * DAY)) == [REMINDER]


def test_unwritable_or_damaged_record_is_harmless(tmp_path):
    (tmp_path / "rec").write_text("a file, not a directory")
    test = _selftest(tmp_path)
    test.tick(WEEK)
    _play(test, build_t3(3200, 15, 16000))
    assert _titles(test.tick(WEEK + timedelta(hours=1))) == ["Self-test passed"]
    (tmp_path / "rec").unlink()
    (tmp_path / "rec").mkdir()
    (tmp_path / "rec" / "passed.txt").write_text("garbage")
    assert _titles(_selftest(tmp_path).tick(WEEK)) == []


def test_run_in_a_test_week_still_sends_the_urgent_alert(monkeypatch, tmp_path):
    from test_alarm_evidence import SR
    from test_hotplug_integration import BASE_CONFIG, WIN_S, FakeStream, _patch

    class BurstStream(FakeStream):
        def _pump(self):
            tone = np.sin(2 * np.pi * 3200 * np.arange(self._blocksize) / SR)
            time.sleep(0.3)
            loud = int(15 / WIN_S)
            for i in range(loud + 40):
                if not self._run:
                    return
                frame = tone if i < loud else np.zeros(self._blocksize)
                self._callback(frame[:, None].astype("float32"), self._blocksize, None, None)
                time.sleep(self._interval)

    _patch(monkeypatch)
    cfg = {**BASE_CONFIG, "recording": {"enabled": False, "dir": str(tmp_path)},
           "notification": {**BASE_CONFIG["notification"], "self_test_interval_months": 2}}
    monkeypatch.setattr(monitor, "load_config", lambda *_a, **_k: cfg)
    monkeypatch.setattr(monitor.sd, "InputStream", BurstStream)
    monkeypatch.setattr(monitor, "SELF_TEST_TICK_SECONDS", 0.05)
    monkeypatch.setattr(selftest, "current_period", lambda *_a: datetime.now().replace(
        hour=0, minute=0, second=0, microsecond=0))
    sends = []
    monkeypatch.setattr(monitor.Notifier, "send", lambda self, *a, **k: sends.append(k) or True)
    stop = threading.Event()
    t = threading.Thread(target=monitor.run, kwargs={"config_path": "x", "stop_event": stop},
                         daemon=True)
    t.start()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not any(
            s.get("title") == "Self-test passed" for s in sends):
        time.sleep(0.05)
    stop.set()
    t.join(timeout=5)
    assert not t.is_alive()
    titles = [s.get("title", "SMOKE ALARM") for s in sends]
    assert titles == ["SMOKE ALARM", "Alarm sound stopped", "Self-test passed"]
