"""Calibration (`--calibrate`, `--calibrate-from`): suggest detection settings
from the sound of the real alarm. Prints only; never changes the config."""
import logging
import sys
from dataclasses import dataclass

import numpy as np

from cadence import CadenceTracker

logger = logging.getLogger(__name__)

BIN_HZ = 200
# Half-width of the suggested band: the shipped 3000-3600 Hz band is ±300 too,
# which leaves room for the pitch drifting with temperature and battery.
HALF_BAND_HZ = 300
# Only windows this loud relative to the loudest one count (-20 dB). Without
# it, faint mains hum in a silent room ranks as a perfectly pure tone.
MIN_REL_LEVEL = 0.1
# Below this share of energy in one 200 Hz band, no tone stood out.
MIN_TONE_RATIO = 0.3
LOWEST_HZ = 200


@dataclass
class Calibration:
    bands: list[tuple[int, float]]  # (band start Hz, peak energy ratio), best first
    peak_hz: float
    freq_low_hz: int
    freq_high_hz: int
    peak_ratio: float               # peak energy ratio within the suggested band
    threshold: float
    three_beep: bool


def analyze(samples: np.ndarray, config: dict) -> Calibration | None:
    """Suggested settings for the strongest tone in `samples`; None if no
    tone stands out."""
    rate = config["audio"]["sample_rate"]
    size = int(rate * config["audio"]["window_seconds"])
    windows = samples[:len(samples) // size * size].reshape(-1, size)
    level = np.sqrt((windows ** 2).mean(axis=1))
    if not len(windows) or level.max() == 0:
        return None
    windows = windows[level >= MIN_REL_LEVEL * level.max()]
    power = np.abs(np.fft.rfft(windows * np.hanning(size), axis=1)) ** 2
    freqs = np.fft.rfftfreq(size, d=1.0 / rate)
    power /= np.maximum(power.sum(axis=1, keepdims=True), 1e-30)

    starts = range(LOWEST_HZ, int(rate / 2) - BIN_HZ + 1, BIN_HZ)
    ratio = {lo: float(power[:, (freqs >= lo) & (freqs < lo + BIN_HZ)].sum(axis=1).max())
             for lo in starts}
    bands = sorted(ratio.items(), key=lambda kv: -kv[1])[:5]
    audible = freqs >= LOWEST_HZ
    row, col = np.unravel_index(np.argmax(power[:, audible]), power[:, audible].shape)
    peak_hz = float(freqs[audible][col])
    low = max(LOWEST_HZ, int(round((peak_hz - HALF_BAND_HZ) / 50) * 50))
    high = min(rate // 2, int(round((peak_hz + HALF_BAND_HZ) / 50) * 50))
    peak_ratio = float(power[:, (freqs >= low) & (freqs <= high)].sum(axis=1).max())
    if peak_ratio < MIN_TONE_RATIO:
        return None
    threshold = round(0.7 * peak_ratio, 2)

    tracker = CadenceTracker(rate, config["audio"]["window_seconds"], low, high, threshold)
    three_beep = False
    for i in range(len(samples) // size):
        tracker.feed(samples[i * size:(i + 1) * size])
        three_beep |= tracker.matches()
    return Calibration(bands, peak_hz, low, high, peak_ratio, threshold, three_beep)


def report(samples: np.ndarray, config: dict) -> int:
    """Print the analysis. Returns a process exit code (1 = no tone found)."""
    c = analyze(samples, config)
    if c is None:
        print("No clear tone found. Was the alarm sounding, and loud enough at the mic?")
        return 1
    det = config["detection"]
    print("Strongest 200 Hz bands (peak share of the sound's energy):")
    for lo, r in c.bands:
        print(f"  {lo:5d}-{lo + BIN_HZ} Hz  {r:5.0%}")
    print(f"\nLoudest tone: {c.peak_hz:.0f} Hz")
    print(f"Three-beep pattern: {'yes' if c.three_beep else 'no'}"
          + ("" if c.three_beep else "  (keep require_t3 = false)"))
    inside = det["freq_low_hz"] <= c.peak_hz <= det["freq_high_hz"]
    print(f"Current band {det['freq_low_hz']}-{det['freq_high_hz']} Hz "
          f"{'already covers it' if inside else 'MISSES it: this alarm would not be detected'}.")
    print("\nSuggested settings (for config.local.toml):\n")
    print(f"[detection]\nfreq_low_hz = {c.freq_low_hz}\nfreq_high_hz = {c.freq_high_hz}\n"
          f"energy_ratio_threshold = {c.threshold}")
    if c.threshold > det["energy_ratio_threshold"]:
        # 70 % of a clean close-up recording is a best case: a closed door,
        # distance or a running tap all lower the ratio.
        print(f"\nCaution: that threshold is stricter than your current "
              f"{det['energy_ratio_threshold']}. It fits this recording's conditions; the alarm "
              "will score lower from\nanother room or over other noise. Keep the "
              "lower value unless false alarms are a problem.")
    return 0


def calibrate_from_file(path: str, config: dict) -> int:
    from replay import load_wav

    try:
        samples = load_wav(path, config)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return report(samples, config)


def calibrate_live(seconds: float, config: dict) -> int:
    import sounddevice as sd

    from audio_devices import select_input_device
    from monitor import resolve_device
    from recorder import Recorder

    rate = config["audio"]["sample_rate"]
    if seconds < 2:
        print("error: calibrate for at least 2 seconds", file=sys.stderr)
        return 2
    try:
        device = resolve_device(config["audio"].get("device", ""))
        picked = select_input_device(sd.query_devices(), config["audio"].get("device_priority") or [])
        if picked is not None:
            device = picked[0]
        print(f"Listening for {seconds:.0f}s. Press the alarm's test button now…", flush=True)
        audio = sd.rec(int(seconds * rate), samplerate=rate, channels=1,
                       dtype="float32", device=device)
        sd.wait()
    except sd.PortAudioError as e:
        print(f"error: can't record from the mic ({e}). If the service is using it, "
              "analyse a recording with --calibrate-from instead.", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        sd.stop()
        print("Stopped.")
        return 130
    samples = audio[:, 0]
    recorder = Recorder(config)
    if recorder.enabled:
        recorder._write_event([samples], "calibration")
    return report(samples, config)
