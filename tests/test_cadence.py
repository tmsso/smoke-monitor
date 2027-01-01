"""Three-beep check: matches T3 at any phase/noise/echo, rejects look-alikes,
and never silences a sound that had enough hits for an alarm."""
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from detector import SmokeDetector  # noqa: E402
from monitor import AlarmReporter, load_config  # noqa: E402
from tone import build_t3  # noqa: E402

CONFIG = load_config(str(ROOT / "config.toml"), local=False)
T3_ON = {**CONFIG, "detection": {**CONFIG["detection"], "require_t3": True}}
SR = CONFIG["audio"]["sample_rate"]
WIN = SR // 2


def _beeps(spans, total, hz=3200):
    """Tone during each (start, length) in seconds, over faint noise."""
    x = np.random.default_rng(2).normal(0, 1e-3, int(total * SR))
    t = np.arange(len(x)) / SR
    for start, length in spans:
        a, b = int(start * SR), int((start + length) * SR)
        x[a:b] += 0.5 * np.sin(2 * np.pi * hz * t[a:b])
    return x.astype(np.float32)


def _run(signal, config=T3_ON):
    det = SmokeDetector(config)
    return [det.analyze_window(signal[i * WIN:(i + 1) * WIN]) for i in range(len(signal) // WIN)]


def _lead(signal, seconds):
    noise = np.random.default_rng(3).normal(0, 1e-3, int(seconds * SR))
    return np.concatenate([noise, signal]).astype(np.float32)


@pytest.mark.parametrize("sigma", [0.0, 0.1, 0.3])
@pytest.mark.parametrize("phase", np.arange(0, 0.5, 0.05))
def test_t3_confirms_at_any_phase_and_noise(phase, sigma):
    x = _lead(build_t3(3200, 20, SR), 2 + phase)
    x = (x + np.random.default_rng(4).normal(0, sigma, len(x))).astype(np.float32)
    ms = _run(x)
    first = next((i for i, m in enumerate(ms) if m.confirmed), None)
    assert first is not None and first * 0.5 <= 2 + phase + 9
    assert not any(m.possible for m in ms)


@pytest.mark.parametrize("rt60", [0.3, 0.6, 1.0])
def test_t3_confirms_with_room_echo(rt60):
    rng = np.random.default_rng(5)
    n = int(rt60 * SR)
    ir = rng.normal(0, 1, n) * 10 ** (-3 * np.arange(n) / n) * 0.02
    ir[0] = 1.0
    dry = _lead(build_t3(3200, 20, SR), 2.2)
    size = len(dry) + n
    wet = np.fft.irfft(np.fft.rfft(dry, size) * np.fft.rfft(ir, size), size)[:len(dry)]
    assert any(m.confirmed for m in _run(wet.astype(np.float32)))


LOOKALIKES = {
    "steady tone": [(2, 20)],
    "endless beeping 0.5/0.5": [(2 + i, 0.5) for i in range(20)],
    "double beeps": [(2 + 3 * g + b, 0.5) for g in range(7) for b in (0, 1)],
    "scattered squeaks": [(2, 0.5), (3.5, 0.4), (5.5, 0.5), (7, 0.5), (9, 0.5)],
}


@pytest.mark.parametrize("name", LOOKALIKES)
def test_lookalikes_give_one_possible_notice_not_an_alarm(name):
    x = _beeps(LOOKALIKES[name], 35)
    assert any(m.confirmed for m in _run(x, CONFIG)), "must alarm under today's rule"
    ms = _run(x)
    assert not any(m.confirmed for m in ms)
    assert sum(m.possible for m in ms) == 1
    assert not any(m.ambiguous for m in ms)


def test_possible_notice_for_a_steady_tone_within_9s_of_crossing():
    ms = _run(_beeps([(2, 30)], 35))
    crossed = next(i for i, m in enumerate(ms) if m.candidate)
    fired = next(i for i, m in enumerate(ms) if m.possible)
    assert (fired - crossed) * 0.5 <= 9


def test_alarm_starting_during_another_sound_still_confirms():
    steady = _beeps([(2, 12)], 15)
    ms = _run(np.concatenate([steady, build_t3(3200, 20, SR)]).astype(np.float32))
    assert any(m.confirmed for m in ms)


def test_off_by_default_and_off_means_todays_rule():
    assert CONFIG["detection"]["require_t3"] is False
    for spans in LOOKALIKES.values():
        ms = _run(_beeps(spans, 35), CONFIG)
        assert all(m.confirmed == m.candidate for m in ms)
        assert not any(m.possible for m in ms)


def test_possible_push_is_high_priority_with_cooldown():
    class Sender:
        sent = []

        def send(self, **kw):
            self.sent.append(kw)

    now = [0.0]
    sender = Sender()
    rep = AlarmReporter(CONFIG, sender, clock=lambda: now[0])
    for _ in range(2):
        for m in _run(_beeps([(2, 6)], 20)):
            rep.window(m)
    assert [s["title"] for s in sender.sent] == ["Possible smoke alarm"]
    assert sender.sent[0]["priority"] == "high"
    now[0] = CONFIG["notification"]["cooldown_minutes"] * 60
    for m in _run(_beeps([(2, 6)], 20)):
        rep.window(m)
    assert len(sender.sent) == 2


@pytest.mark.parametrize("alarm", [True, False])
def test_replay_reports_the_pattern_verdict(tmp_path, capsys, alarm):
    from recorder import wav_bytes
    from replay import replay_file

    x = _lead(build_t3(3200, 12, SR), 2) if alarm else _beeps([(2, 10)], 20)
    path = tmp_path / "x.wav"
    path.write_bytes(wav_bytes(x, SR))
    assert replay_file(str(path), T3_ON) == 0
    out = capsys.readouterr().out
    assert f"three-beep pattern: {'yes' if alarm else 'no'} (require_t3 is on)" in out
    assert ("alarm would have fired" in out) is alarm
    assert ("possible-alarm notice at" in out) is not alarm
