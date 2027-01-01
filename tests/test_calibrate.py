"""Calibration finds the alarm's pitch and suggests settings that detect it."""
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import calibrate  # noqa: E402
from detector import SmokeDetector  # noqa: E402
from monitor import load_config  # noqa: E402
from recorder import wav_bytes  # noqa: E402
from tone import build_t3  # noqa: E402

CONFIG = load_config(str(ROOT / "config.toml"), local=False)
SR = CONFIG["audio"]["sample_rate"]
WIN = SR // 2


def _room(tone, hum=0.002):
    """Tone after 3 s of a quiet room with 50 Hz-harmonic hum."""
    x = np.concatenate([np.zeros(3 * SR, dtype=np.float32), tone, np.zeros(3 * SR, dtype=np.float32)])
    t = np.arange(len(x)) / SR
    noise = np.random.default_rng(0).normal(0, 1e-3, len(x))
    return (x + hum * np.sin(2 * np.pi * 250 * t) + noise).astype(np.float32)


@pytest.mark.parametrize("hz", [3200, 2800, 520])
def test_suggested_settings_contain_the_tone_and_detect_it(hz):
    x = _room(build_t3(hz, 12, SR) * 0.3)
    c = calibrate.analyze(x, CONFIG)
    assert abs(c.peak_hz - hz) <= 5
    assert c.freq_low_hz < hz < c.freq_high_hz
    assert c.threshold == pytest.approx(0.7 * c.peak_ratio, abs=0.01)
    assert any(lo <= hz < lo + 200 for lo, _ in c.bands[:1])
    assert c.three_beep
    cfg = {**CONFIG, "detection": {**CONFIG["detection"], "freq_low_hz": c.freq_low_hz,
                                   "freq_high_hz": c.freq_high_hz,
                                   "energy_ratio_threshold": c.threshold}}
    det = SmokeDetector(cfg)
    assert any(det.analyze_window(x[i * WIN:(i + 1) * WIN]).confirmed for i in range(len(x) // WIN))


def test_noise_and_silence_suggest_nothing(capsys):
    noise = np.random.default_rng(1).normal(0, 0.1, 10 * SR).astype(np.float32)
    assert calibrate.report(noise, CONFIG) == 1
    assert calibrate.report(np.zeros(10 * SR, dtype=np.float32), CONFIG) == 1
    assert "No clear tone" in capsys.readouterr().out


def test_steady_tone_is_reported_as_not_three_beep():
    t = np.arange(8 * SR) / SR
    assert not calibrate.analyze(_room(0.3 * np.sin(2 * np.pi * 3200 * t)), CONFIG).three_beep


def test_from_file_warns_when_current_band_misses_the_alarm(tmp_path, capsys):
    path = tmp_path / "a.wav"
    path.write_bytes(wav_bytes(_room(build_t3(2800, 12, SR) * 0.3), SR))
    assert calibrate.calibrate_from_file(str(path), CONFIG) == 0
    assert "MISSES it" in capsys.readouterr().out
    assert calibrate.calibrate_from_file(str(tmp_path / "nope.wav"), CONFIG) == 2


@pytest.mark.parametrize("recording", [True, False])
def test_live_records_analyses_and_saves_only_if_enabled(monkeypatch, tmp_path, capsys, recording):
    import sounddevice as sd

    monkeypatch.setattr(sd, "query_devices", lambda *a, **k: [])
    monkeypatch.setattr(sd, "rec", lambda n, **k: _room(build_t3(3200, 12, SR) * 0.3)[:n, None])
    monkeypatch.setattr(sd, "wait", lambda: None)
    cfg = {**CONFIG, "recording": {**CONFIG["recording"], "enabled": recording,
                                   "dir": str(tmp_path / "rec")}}
    assert calibrate.calibrate_live(18, cfg) == 0
    assert "3200 Hz" in capsys.readouterr().out
    assert len(list(tmp_path.glob("rec/*-calibration.wav"))) == int(recording)


def test_mic_busy_is_a_clear_error(monkeypatch, capsys):
    import sounddevice as sd

    def busy(*a, **k):
        raise sd.PortAudioError("Device unavailable")

    monkeypatch.setattr(sd, "query_devices", lambda *a, **k: [])
    monkeypatch.setattr(sd, "rec", busy)
    assert calibrate.calibrate_live(5, CONFIG) == 2
    assert "--calibrate-from" in capsys.readouterr().err
