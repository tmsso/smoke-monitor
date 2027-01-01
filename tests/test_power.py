"""Power alerts (Batch 4): AC loss cooldown (unchanged) and low-battery
escalation, driven through the pure PowerWatcher with simulated readings."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from monitor import PowerWatcher, _read_battery_percent, load_config  # noqa: E402

CONFIG = load_config(str(ROOT / "config.toml"), local=False)


def _watcher(**ntf):
    return PowerWatcher({**CONFIG, "notification": {**CONFIG["notification"], **ntf}})


def _discharge(w, levels, t0=100.0):
    notes = []
    for i, c in enumerate(levels):
        notes += w.step(False, c, t0 + 30 * i)
    return notes


def test_three_escalating_alerts_on_the_way_down_none_on_repeat():
    w = _watcher()
    assert w.start(True, 0.0) == []
    notes = _discharge(w, [60, 40, 21, 20, 20, 19, 15, 11, 10, 10, 9, 6, 5, 5, 4, 3])
    battery = [n for n in notes if n["title"] == "LOW BATTERY"]
    assert [n["priority"] for n in battery] == ["high", "urgent", "urgent"]
    assert ["20%" in battery[0]["message"], "10%" in battery[1]["message"],
            "5%" in battery[2]["message"]] == [True, True, True]
    # The one AC-loss alert from the first step.
    assert [n["title"] for n in notes].count("POWER ALERT") == 1


def test_flags_reset_when_ac_returns():
    w = _watcher()
    w.start(True, 0.0)
    _discharge(w, [19])
    w.step(True, 30, 1000.0)
    again = _discharge(w, [19], t0=1e6)
    assert [n["title"] for n in again if n["title"] == "LOW BATTERY"] == ["LOW BATTERY"]


def test_big_jump_sends_one_alert_for_the_lowest_level():
    w = _watcher()
    w.start(False, 0.0)
    notes = w.step(False, 4, 30.0) + w.step(False, 3, 60.0)
    assert len(notes) == 1 and notes[0]["priority"] == "urgent" and "4%" in notes[0]["message"]


def test_no_battery_alerts_on_ac_or_when_unreadable_or_off():
    w = _watcher()
    w.start(True, 0.0)
    assert w.step(True, 3, 30.0) == []
    w2 = _watcher()
    w2.start(False, 0.0)
    assert w2.step(False, None, 30.0) == []
    w3 = _watcher(low_battery_percent=0)
    w3.start(False, 0.0)
    assert w3.step(False, 2, 30.0) == []


def test_ac_loss_behaviour_unchanged_start_on_battery_and_cooldown():
    w = _watcher()
    assert [n["title"] for n in w.start(False, 0.0)] == ["POWER ALERT"]
    w.step(True, 90, 30.0)
    assert w.step(False, 90, 60.0) == []          # inside the 30 min cooldown
    w.step(True, 90, 90.0)
    assert [n["title"] for n in w.step(False, 90, 2000.0)] == ["POWER ALERT"]


def test_read_battery_prefers_bat0_then_bat1(tmp_path):
    assert _read_battery_percent(tmp_path) is None
    (tmp_path / "BAT1").mkdir()
    (tmp_path / "BAT1" / "capacity").write_text("57\n")
    assert _read_battery_percent(tmp_path) == 57
    (tmp_path / "BAT0").mkdir()
    (tmp_path / "BAT0" / "capacity").write_text("12\n")
    assert _read_battery_percent(tmp_path) == 12


def _titles(notes):
    return [n["title"] for n in notes]


def test_loss_restore_cycle_is_exactly_two_notifications_in_order():
    w = _watcher()
    notes = w.start(True, 0.0)
    for i, ac in enumerate([True, False, False, True, True]):
        notes += w.step(ac, 90, 30.0 * (i + 1))
    assert _titles(notes) == ["POWER ALERT", "Power restored"]
    assert notes[1]["priority"] == "low"


def test_no_restored_without_a_loss_alert_this_session():
    w = _watcher()
    w.start(True, 0.0)
    w.step(False, 90, 30.0)          # alerted
    w.step(True, 90, 60.0)           # restored (paired)
    # Second loss inside the cooldown: no alert → no orphan "restored" either.
    notes = w.step(False, 90, 90.0) + w.step(True, 90, 120.0)
    assert notes == []


def test_restored_after_starting_on_battery():
    w = _watcher()
    assert _titles(w.start(False, 0.0)) == ["POWER ALERT"]
    assert _titles(w.step(True, 50, 30.0)) == ["Power restored"]
