"""Self-test reminder: schedule, heard / not heard, alarms never muted."""
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import monitor  # noqa: E402
import selftest  # noqa: E402
from detector import SmokeDetector  # noqa: E402
from monitor import load_config  # noqa: E402
from selftest import REMINDER, SelfTest, next_self_test, parse_schedule, run_self_test  # noqa: E402
from tone import build_t3  # noqa: E402

CONFIG = load_config(str(ROOT / "config.toml"), local=False)
WIN = 8000


def test_shipped_schedule_is_every_two_months():
    assert parse_schedule(CONFIG["notification"]) == (2, 11, 0)


@pytest.mark.parametrize("now, expected", [
    (datetime(2027, 1, 1, 20, 0), datetime(2027, 1, 2, 11, 0)),
    (datetime(2027, 1, 2, 11, 0), datetime(2027, 3, 6, 11, 0)),   # strictly after
    (datetime(2027, 2, 10), datetime(2027, 3, 6, 11, 0)),
    (datetime(2027, 11, 20), datetime(2028, 1, 1, 11, 0)),        # over new year
])
def test_next_date(now, expected):
    due = next_self_test(now, 2, 11, 0)
    assert due == expected and due.weekday() == 5


def test_one_year_has_six_tests_and_restarts_dont_shift_them():
    now, seen = datetime(2026, 12, 31), []
    while (now := next_self_test(now, 2, 11, 0)).year == 2027:
        seen.append(now.month)
    assert seen == [1, 3, 5, 7, 9, 11]


def test_absent_or_zero_is_off_and_bad_values_fail():
    assert parse_schedule({}) is None
    assert parse_schedule({"self_test_interval_months": 0}) is None
    for bad in ({"self_test_interval_months": 5}, {"self_test_interval_months": -1},
                {"self_test_interval_months": 2, "self_test_time": "25:00"}):
        with pytest.raises(ValueError, match="self_test"):
            parse_schedule(bad)


def _round(signal):
    """Run a full round on a simulated clock: each waited second feeds 1 s of audio."""
    det, test, sent, pos = SmokeDetector(CONFIG), SelfTest(), [], [0]

    def wait(seconds):
        for _ in range(int(seconds) * 2):
            chunk = signal[pos[0]:pos[0] + WIN]
            pos[0] += WIN
            test.observe(det.analyze_window(chunk if len(chunk) == WIN else np.zeros(WIN)))
        return False

    run_self_test(test, lambda **kw: sent.append(kw), wait)
    return sent, pos[0] / 16000


def test_pressing_the_button_passes():
    x = np.concatenate([np.zeros(30 * 16000), build_t3(3200, 10, 16000)]).astype(np.float32)
    sent, seconds = _round(x)
    assert sent[0] == REMINDER
    assert sent[1]["title"] == "Self-test passed" and "3200 Hz" in sent[1]["message"]
    assert seconds < 90  # doesn't wait out the 10 minutes


def test_silence_reports_not_heard_after_ten_minutes():
    sent, seconds = _round(np.zeros(WIN, dtype=np.float32))
    assert [s["title"] for s in sent] == [REMINDER["title"], "Self-test: alarm NOT heard"]
    assert sent[1]["priority"] == "high" and seconds == 600


def test_sound_outside_the_test_is_ignored():
    det, test = SmokeDetector(CONFIG), SelfTest()
    x = build_t3(3200, 10, 16000)
    for i in range(len(x) // WIN):
        test.observe(det.analyze_window(x[i * WIN:(i + 1) * WIN]))
    assert not test.heard.is_set()


def test_run_during_a_self_test_still_sends_the_urgent_alert(monkeypatch):
    from test_alarm_evidence import SR
    from test_hotplug_integration import BASE_CONFIG, FakeStream, _patch

    class ToneStream(FakeStream):
        def _pump(self):
            tone = np.sin(2 * np.pi * 3200 * np.arange(self._blocksize) / SR)
            time.sleep(0.5)
            while self._run:
                self._callback(tone[:, None].astype("float32"), self._blocksize, None, None)
                time.sleep(self._interval)

    _patch(monkeypatch)
    cfg = {**BASE_CONFIG, "notification": {**BASE_CONFIG["notification"],
                                           "self_test_interval_months": 2}}
    monkeypatch.setattr(monitor, "load_config", lambda *_a, **_k: cfg)
    monkeypatch.setattr(monitor.sd, "InputStream", ToneStream)
    dues = iter([datetime(2020, 1, 1), datetime.now()])  # first one is stale → skipped
    monkeypatch.setattr(monitor, "next_self_test",
                        lambda *_a: next(dues, datetime(2100, 1, 1)))
    monkeypatch.setattr(selftest, "SETTLE_SECONDS", 0.2)
    sends = []
    monkeypatch.setattr(monitor.Notifier, "send", lambda self, *a, **k: sends.append(k) or True)
    stop = threading.Event()
    t = threading.Thread(target=monitor.run, kwargs={"config_path": "x", "stop_event": stop},
                         daemon=True)
    t.start()
    time.sleep(4)
    stop.set()
    t.join(timeout=5)
    assert not t.is_alive()
    titles = [s.get("title", "SMOKE ALARM") for s in sends]
    assert titles == [REMINDER["title"], "SMOKE ALARM", "Self-test passed"]
