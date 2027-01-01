"""Alarms explain themselves: evidence in the alert, log and stop follow-up."""
import logging
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import monitor  # noqa: E402
from detector import PATTERN_MAX, SmokeDetector  # noqa: E402
from monitor import AlarmReporter, heartbeat_status, load_config  # noqa: E402
from tone import _beep, build_t3  # noqa: E402

CONFIG = load_config(str(ROOT / "config.toml"), local=False)
SR = CONFIG["audio"]["sample_rate"]
WIN = SR // 2


class _Sender:
    def __init__(self):
        self.sent = []

    def send(self, **kw):
        self.sent.append(kw)


def _scattered(hits_at, n_windows=40, hz=3200):
    """Single half-second beeps in the given windows: squeaks, not an alarm."""
    x = np.random.default_rng(1).normal(0, 1e-3, n_windows * WIN)
    for i in hits_at:
        x[i * WIN:(i + 1) * WIN] += _beep(hz, SR)[:WIN]
    return x.astype(np.float32)


def _drive(signal):
    """Detector + reporter wired as in process_loop. Returns (alert texts, follow-ups)."""
    det, sender = SmokeDetector(CONFIG), _Sender()
    rep, alerts = AlarmReporter(CONFIG, sender), []
    for i in range(len(signal) // WIN):
        m = det.analyze_window(signal[i * WIN:(i + 1) * WIN])
        if m.confirmed and not alerts:
            alerts.append(rep.alert_message(m))
            rep.alerted()
        rep.window(m)
    return alerts, sender.sent


def test_scattered_sounds_alarm_carries_pattern_and_stop_followup(caplog):
    # The shape inferred for the 2026-12-30 false alarm: 5 hits over 7.5 s.
    with caplog.at_level(logging.WARNING):
        alerts, sent = _drive(_scattered([2, 5, 9, 12, 16]))
    assert len(alerts) == 1
    assert "3200 Hz" in alerts[0] and "5 hits in 8 s" in alerts[0]
    assert alerts[0].startswith("Smoke alarm detected on ")
    assert "pattern X..X...X..X...X" in caplog.text
    assert [s["title"] for s in sent] == ["Alarm sound stopped"]
    assert "lasted 8 s" in sent[0]["message"] and "please check" in sent[0]["message"]
    assert sent[0]["priority"] == "default"


def test_ongoing_alarm_sends_no_stop_followup():
    alerts, sent = _drive(build_t3(3200, 40, SR))
    assert alerts and sent == []


def test_stop_followup_needs_a_queued_alert():
    """An alarm inside the cooldown sent nothing, so gets no 'stopped' push."""
    det, sender = SmokeDetector(CONFIG), _Sender()
    rep = AlarmReporter(CONFIG, sender)
    x = _scattered([2, 5, 9, 12, 16])
    for i in range(len(x) // WIN):
        rep.window(det.analyze_window(x[i * WIN:(i + 1) * WIN]))
    assert sender.sent == []


def test_evidence_failure_never_blocks_the_alert():
    rep = AlarmReporter(CONFIG, _Sender())
    assert rep.alert_message(SimpleNamespace(episode=None)) == ""
    assert rep.alert_message(SimpleNamespace(episode=object())) == ""
    assert rep.alert_message(SimpleNamespace()) == ""


def test_pattern_is_bounded_in_a_long_alarm():
    det = SmokeDetector(CONFIG)
    x = build_t3(3200, 120, SR)
    for i in range(len(x) // WIN):
        m = det.analyze_window(x[i * WIN:(i + 1) * WIN])
    assert m.episode.windows > PATTERN_MAX and len(m.episode.pattern) == PATTERN_MAX


def test_heartbeat_says_when_the_peak_was():
    stats = {"device": "m", "windows": 1, "overflows": 0, "peak_ratio": 0.86,
             "silent": False, "stalled": False, "worker_alive": True}
    assert "ratio 0.86," in heartbeat_status(stats)[1]
    stats["peak_at"] = datetime(2026, 12, 30, 16, 18)
    assert "ratio 0.86 at 16:18," in heartbeat_status(stats)[1]


def test_run_delivers_evidence_end_to_end(monkeypatch):
    """Real run() and AlertSender with a fake mic playing a continuous tone."""
    from test_hotplug_integration import FakeStream, _patch

    class ToneStream(FakeStream):
        def _pump(self):
            tone = np.sin(2 * np.pi * 3200 * np.arange(self._blocksize) / SR)
            while self._run:
                self._callback(tone[:, None].astype("float32"), self._blocksize, None, None)
                time.sleep(self._interval)

    _patch(monkeypatch)
    monkeypatch.setattr(monitor.sd, "InputStream", ToneStream)
    sends = []
    monkeypatch.setattr(monitor.Notifier, "send", lambda self, *a, **k: sends.append(k) or True)
    stop = threading.Event()
    t = threading.Thread(target=monitor.run, kwargs={"config_path": "x", "stop_event": stop},
                         daemon=True)
    t.start()
    time.sleep(1.5)
    stop.set()
    t.join(timeout=5)
    assert len(sends) == 1
    assert "3200 Hz" in sends[0]["message"]
    assert sends[0].get("priority", "urgent") == "urgent"
