"""Near-miss (Batch 2): an unconfirmed burst of alarm-band hits is reported
once the history clears; a real alarm still confirms and is not a near-miss.

Uses the shipped config.toml so the defaults that actually run are covered.
"""
import sys
import wave
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from detector import SmokeDetector  # noqa: E402
from monitor import load_config  # noqa: E402
from recorder import Recorder  # noqa: E402
from replay import replay_file  # noqa: E402
from tone import _beep, build_t3  # noqa: E402

CONFIG = load_config(str(ROOT / "config.toml"), local=False)
SR = CONFIG["audio"]["sample_rate"]
WIN = int(SR * CONFIG["audio"]["window_seconds"])


def _quiet(seconds):
    return np.zeros(int(SR * seconds), dtype=np.float32) + 1e-4


def _one_t3_group():
    """2 s quiet, ONE T3 group (3 × 0.5 s beeps), 12 s quiet (history clears).

    Named for ROADMAP's "short 2-beep burst" done-check, but two
    window-aligned beeps score only 2 hits — below ambiguous_windows = 3 —
    so the shortest burst that is a near-miss at every phase is one T3 group.
    """
    group = build_t3(3200, 2.5, SR) * 0.9
    return np.concatenate([_quiet(2), group, _quiet(12)]).astype(np.float32)


def _run(signal, config=CONFIG):
    det = SmokeDetector(config)
    out = [det.analyze_window(signal[i * WIN:(i + 1) * WIN]) for i in range(len(signal) // WIN)]
    return out


def test_shipped_default_is_three():
    assert CONFIG["detection"]["ambiguous_windows"] == 3


def test_one_t3_group_is_one_near_miss_not_an_alarm():
    ms = _run(_one_t3_group())
    assert not any(m.confirmed for m in ms)
    amb = [i for i, m in enumerate(ms) if m.ambiguous]
    assert len(amb) == 1
    # Burst = first hit through the window the last hit left the history.
    assert ms[amb[0]].episode_windows >= CONFIG["detection"]["confirm_out_of"]


def test_sustained_t3_alarm_confirms_and_is_never_a_near_miss():
    sig = np.concatenate([_quiet(2), build_t3(3200, 20, SR) * 0.9, _quiet(12)]).astype(np.float32)
    ms = _run(sig)
    assert any(m.confirmed for m in ms)
    assert not any(m.ambiguous for m in ms)


def test_single_beep_is_below_the_near_miss_threshold():
    beep = _beep(3200, SR)[: SR // 2] * 0.9
    ms = _run(np.concatenate([_quiet(2), beep, _quiet(12)]).astype(np.float32))
    assert max(m.confirm_hits for m in ms) < 3
    assert not any(m.ambiguous for m in ms)


def test_zero_disables_and_bad_values_are_rejected():
    cfg = {**CONFIG, "detection": {**CONFIG["detection"], "ambiguous_windows": 0}}
    assert not any(m.ambiguous for m in _run(_one_t3_group(), cfg))
    for bad in (5, 7, -1):
        cfg = {**CONFIG, "detection": {**CONFIG["detection"], "ambiguous_windows": bad}}
        with pytest.raises(ValueError, match="ambiguous_windows"):
            SmokeDetector(cfg)


def test_absent_key_means_off():
    det = {k: v for k, v in CONFIG["detection"].items() if k != "ambiguous_windows"}
    assert not any(m.ambiguous for m in _run(_one_t3_group(), {**CONFIG, "detection": det}))


def test_recorder_writes_nearmiss_clip_covering_the_burst(tmp_path):
    cfg = {**CONFIG, "recording": {**CONFIG["recording"], "enabled": True,
                                   "dir": str(tmp_path / "rec")}}
    det, rec = SmokeDetector(cfg), Recorder(cfg)
    sig = _one_t3_group()
    for i in range(len(sig) // WIN):
        w = sig[i * WIN:(i + 1) * WIN]
        m = det.analyze_window(w)
        rec.feed(w, m.confirmed)
        if m.ambiguous:
            rec.record_nearmiss(m.episode_windows)
    files = list((tmp_path / "rec").glob("*-nearmiss.wav"))
    assert len(files) == 1
    with wave.open(str(files[0])) as w:
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    # The clip contains the beeps (loud) — not just the quiet tail.
    assert np.abs(pcm).max() > 20000


def test_replay_reports_near_miss(tmp_path, capsys):
    path = tmp_path / "burst.wav"
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
        w.writeframes((np.clip(_one_t3_group(), -1, 1) * 32767).astype("<i2").tobytes())
    assert replay_file(str(path), CONFIG) == 0
    out = capsys.readouterr().out
    assert "no alarm" in out and "near-miss reported at" in out


# --- monitor wiring: cooldown + notify switch ---------------------------------

from monitor import NearMissReporter  # noqa: E402


class _Spy:
    def __init__(self):
        self.calls = []
        self.buffer = None

    def record_nearmiss(self, n):
        self.calls.append(("record", n))

    def send(self, **kw):
        self.calls.append(("send", kw))


def _reporter(notify, t):
    cfg = {**CONFIG, "notification": {**CONFIG["notification"],
                                      "notify_on_ambiguous": notify}}
    spy = _Spy()
    return NearMissReporter(cfg, spy, spy, clock=lambda: t[0]), spy


def test_reporter_records_but_does_not_notify_by_default():
    t = [100.0]
    rep, spy = _reporter(CONFIG["notification"]["notify_on_ambiguous"], t)
    assert rep.report(20)
    assert spy.calls == [("record", 20)]


def test_reporter_notifies_when_enabled_with_cooldown():
    t = [100.0]
    rep, spy = _reporter(True, t)
    assert rep.report(20)
    kinds = [c[0] for c in spy.calls]
    assert kinds == ["record", "send"]
    assert spy.calls[1][1]["priority"] != "urgent"
    t[0] += 29 * 60
    assert not rep.report(20)          # inside the 30 min default cooldown
    t[0] += 2 * 60
    assert rep.report(20)
    assert [c[0] for c in spy.calls].count("send") == 2
