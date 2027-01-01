#!/usr/bin/env python3
import logging
import os
import queue
import threading
import time
import tomllib
from datetime import datetime, timedelta
import numpy as np
import sounddevice as sd
from pathlib import Path

from audio_devices import (
    better_device,
    describe_device,
    diagnose_stream,
    select_input_device,
)
from detector import SmokeDetector
from notifier import KINDS, SMOKE_MESSAGE, AlertSender, Notifier
from selftest import SelfTest, next_self_test, parse_schedule, run_self_test
from recorder import CLIP_MAX_SECONDS, Recorder, RollingBuffer, wav_bytes

# No audio window for this long ⇒ the device stopped delivering (unplug that
# PortAudio didn't raise on). ~10 missed 0.5 s windows; not user-configurable.
STREAM_STALL_SECONDS = 5.0
# How often the supervised loop re-checks the priority list for a better mic
# and how often it retries opening a device after a loss.
DEVICE_RETRY_SECONDS = 5.0

# A self-test reminder later than this (laptop was suspended) is skipped.
SELF_TEST_MAX_LATE = timedelta(hours=1)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)
# httpx logs every request URL at INFO, and the URL contains the secret ntfy
# topic; Notifier logs its own URL-free line instead.
logging.getLogger("httpx").setLevel(logging.WARNING)


# Valid settings that config.toml only mentions in comments, so a local file
# using them isn't reported as a typo.
OPTIONAL_SETTINGS = {"notification.style", "notification.ntfy_topic"}


def merge_config(base: dict, override: dict, prefix: str = "") -> tuple[dict, list[str], list[str]]:
    """Merge `override` into a copy of `base`, table by table.

    Returns (merged, overridden key names, names not present in base). Lists
    and plain values replace; only tables merge.
    """
    merged, changed, unknown = dict(base), [], []
    for key, value in override.items():
        name = prefix + key
        if isinstance(value, dict) and isinstance(base.get(key, {}), dict):
            if key not in base:
                unknown.append(name)
            merged[key], sub_changed, sub_unknown = merge_config(base.get(key, {}), value, name + ".")
            changed += sub_changed
            # An unknown table is reported once, not once per key in it.
            unknown += sub_unknown if key in base else []
        else:
            if key not in base:
                unknown.append(name)
            changed.append(name)
            merged[key] = value
    return merged, changed, unknown


def load_config(path: str = "config.toml", local: bool = True) -> dict:
    """Load the config, plus machine-specific overrides from a git-ignored
    sibling (`config.toml` → `config.local.toml`) if it exists.

    The tracked file can then stay unmodified, so `git pull` never refuses
    because of a local setting. `local=False` reads only the tracked file.
    """
    with open(path, "rb") as f:
        config = tomllib.load(f)
    local_path = Path(path).with_suffix(".local.toml")
    if not local or not local_path.exists():
        return config
    with open(local_path, "rb") as f:
        config, changed, unknown = merge_config(config, tomllib.load(f))
    # Key names only: a value could be a private topic.
    logger.info("Settings overridden by %s: %s", local_path.name, ", ".join(changed) or "none")
    unknown = [name for name in unknown if name not in OPTIONAL_SETTINGS]
    if unknown:
        logger.warning("%s: not in %s, check for typos: %s",
                       local_path.name, Path(path).name, ", ".join(unknown))
    return config


def load_dotenv(path: str = ".env") -> None:
    """Load KEY=value pairs from a .env file without overriding existing env vars.

    Keeps parity with systemd's EnvironmentFile so manual runs work too. Values
    already set in the environment (e.g. by systemd or the shell) take precedence.
    """
    env_path = Path(path)
    if not env_path.exists():
        return
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        line = line.removeprefix("export ").strip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def resolve_device(device_setting):
    """Return None (system default) or the configured device name/index."""
    if device_setting == "" or device_setting is None:
        return None
    try:
        return int(device_setting)
    except (ValueError, TypeError):
        return device_setting


AC_STATUS_PATH = Path("/sys/class/power_supply/AC/online")


def _read_ac_online() -> bool | None:
    """Return True if on AC power, False if on battery, None if unreadable."""
    try:
        return AC_STATUS_PATH.read_text().strip() == "1"
    except OSError:
        return None


POWER_SUPPLY_DIR = Path("/sys/class/power_supply")


def _read_battery_percent(base: Path | None = None) -> int | None:
    """Battery capacity in percent from BAT0 (BAT1 as fallback); None if no
    battery is readable."""
    base = POWER_SUPPLY_DIR if base is None else base
    for name in ("BAT0", "BAT1"):
        try:
            return int((base / name / "capacity").read_text().strip())
        except (OSError, ValueError):
            continue
    return None


class PowerWatcher:
    """Pure power-alert logic: feed it readings, get back the notifications to
    send (Notifier.send kwargs). No I/O, so tests can drive it with simulated
    AC / capacity values.

    - AC loss: one alert, rate-limited by power_loss_cooldown_minutes.
    - AC restored: low-priority notice, only if a loss alert was sent and
      not yet paired with a restore — so alerts always come in loss/restore
      pairs and a loss swallowed by the cooldown gets no orphan "restored".
    - Low battery (on battery only): one alert per threshold crossing —
      low_battery_percent (high priority), then 10 % and 5 % (urgent). The
      sent-flags reset when AC returns. low_battery_percent = 0 turns it off.
    """

    LOSS = {"message": "Laptop lost AC power!", "title": "POWER ALERT",
            "tags": "electric_plug,warning", "kind": "power"}

    def __init__(self, config: dict):
        ntf = config["notification"]
        self._cooldown = ntf.get("power_loss_cooldown_minutes", 30) * 60
        low = int(ntf.get("low_battery_percent", 20))
        # Fixed escalation below the configurable first step.
        self._thresholds = sorted({t for t in (low, 10, 5) if 0 < t <= low}, reverse=True)
        self._battery_sent: set[int] = set()
        self._last_loss: float | None = None
        self._loss_unpaired = False
        self.previous_ac: bool | None = None

    def start(self, ac: bool, now: float) -> list[dict]:
        """First reading at startup. Starting on battery alerts immediately."""
        self.previous_ac = ac
        if ac:
            return []
        logger.warning("Started on battery power — sending notification")
        self._last_loss = now
        self._loss_unpaired = True
        return [dict(self.LOSS)]

    def step(self, ac: bool, capacity: int | None, now: float) -> list[dict]:
        out: list[dict] = []
        if self.previous_ac and not ac:
            if cooldown_elapsed(self._last_loss, now, self._cooldown):
                self._last_loss = now
                self._loss_unpaired = True
                logger.warning("AC power lost — sending notification")
                out.append(dict(self.LOSS))
            else:
                remaining = int(self._cooldown - (now - self._last_loss))
                logger.info("Power loss detected but in cooldown (%ds remaining)", remaining)
        if ac and self.previous_ac is False and self._loss_unpaired:
            self._loss_unpaired = False
            logger.info("AC power restored — sending notification")
            out.append({"message": "AC power restored.", "title": "Power restored",
                        "tags": "electric_plug,white_check_mark", "priority": "low",
                        "kind": "power_restored"})
        if ac:
            self._battery_sent.clear()
        elif capacity is not None:
            out.extend(self._battery_alerts(capacity))
        self.previous_ac = ac
        return out

    def _battery_alerts(self, capacity: int) -> list[dict]:
        # Only the lowest newly-crossed threshold is sent (a jump from 25 % to
        # 4 % sends one urgent alert, not three), but all crossed ones are
        # marked so none fires later in this discharge.
        crossed = [t for t in self._thresholds if capacity <= t and t not in self._battery_sent]
        if not crossed:
            return []
        self._battery_sent.update(crossed)
        t = min(crossed)
        first = t == self._thresholds[0]
        logger.warning("Battery at %d%% (threshold %d%%) — sending notification", capacity, t)
        return [{"message": f"Battery at {capacity}% and discharging — plug the laptop in.",
                 "kind": "battery", "title": "LOW BATTERY", "tags": "battery,warning",
                 "priority": "high" if first else "urgent"}]


# How often a non-zero count of audio input overflows is summarised in the log.
OVERFLOW_SUMMARY_SECONDS = 3600.0
_OTHER_STATUS_FLAGS = ("input_underflow", "output_overflow", "output_underflow", "priming_output")


def is_overflow_only(status) -> bool:
    """True if a PortAudio callback status carries only `input_overflow` — the
    ~6/day harmless case that gets counted instead of logged per occurrence."""
    return bool(getattr(status, "input_overflow", False)) and not any(
        getattr(status, f, False) for f in _OTHER_STATUS_FLAGS
    )


def health_problems(stats: dict) -> list[str]:
    """Human-readable problems in a health snapshot; empty list = healthy.

    `stats` keys: device, windows, overflows, peak_ratio (all since the last
    report), silent, stalled, worker_alive.
    """
    problems = []
    if not stats["worker_alive"]:
        problems.append("audio processing worker is dead")
    if stats["stalled"]:
        problems.append("no audio arriving from the mic")
    if stats["silent"]:
        problems.append("mic delivers pure silence (muted or unplugged?)")
    if stats["windows"] == 0:
        problems.append("no audio analysed since the last heartbeat")
    return problems


def heartbeat_status(stats: dict) -> tuple[str, str, str, str]:
    """Build the heartbeat from health stats → (title, message, priority, tags).

    `stats` keys: device, windows, overflows, peak_ratio (all since the last
    heartbeat), silent, stalled, worker_alive; optional peak_at. Any problem turns the
    heartbeat into a louder DEGRADED message instead of a blanket "OK".
    """
    problems = health_problems(stats)
    peak_at = stats.get("peak_at")
    at = f" at {peak_at:%H:%M}" if peak_at else ""
    details = (
        f"Mic: {stats['device']}. Since last heartbeat: {stats['windows']} windows "
        f"analysed, peak band ratio {stats['peak_ratio']:.2f}{at}, "
        f"{stats['overflows']} input overflows."
    )
    if problems:
        return ("Smoke Monitor DEGRADED", "Problem: " + "; ".join(problems) + ". " + details,
                "default", "warning")
    return ("Smoke Monitor OK", "Running normally. " + details, "low", "white_check_mark")


def next_heartbeat(first: datetime, interval: timedelta, now: datetime) -> datetime:
    """The first `first + k × interval` (k ≥ 0) strictly after `now`.

    Anchored to the original schedule, so send latency never accumulates
    (it drifted 09:00:08 → 09:01:26 over 97 days), and missed slots after a
    suspend are skipped rather than fired in a burst. Naive local datetimes
    keep 09:00 at 09:00 across DST changes.
    """
    if now < first:
        return first
    k = int((now - first) / interval) + 1
    return first + k * interval


def wait_until(target: datetime, now_fn, wait_fn, max_chunk: float = 60.0) -> bool:
    """Sleep until wall-clock `target`; True if `wait_fn` reported a stop.

    Waits in chunks and re-reads the clock, because one long monotonic wait
    lands an hour off when DST changes (or the clock is stepped) mid-wait.
    """
    while True:
        remaining = (target - now_fn()).total_seconds()
        if remaining <= 0:
            return False
        if wait_fn(min(remaining, max_chunk)):
            return True


class WorkerDied(RuntimeError):
    """The audio-processing thread died or stopped keeping up. run() raises it
    so the process exits non-zero and systemd restarts it."""


def worker_verdict(alive: bool, now: float, last_window_ts, last_processed_ts,
                   stall_seconds: float) -> str:
    """'ok', 'dead' (worker thread gone) or 'stuck' (windows still arrive but
    none processed successfully for 2 × stall_seconds — hung, or failing on
    every window). Pure, so tests can drive it."""
    if not alive:
        return "dead"
    if last_window_ts is None or last_processed_ts is None:
        return "ok"
    if now - last_window_ts < stall_seconds and now - last_processed_ts > 2 * stall_seconds:
        return "stuck"
    return "ok"


def cooldown_elapsed(last: float | None, now: float, seconds: float) -> bool:
    """True if an alert may fire: none sent yet, or `seconds` passed since `last`.

    `last` must start as None, not 0.0 — `time.monotonic()` counts from boot on
    Linux, so a 0.0 start makes the first `seconds` after a reboot look like a
    cooldown and silently drops the first alarm.
    """
    return last is None or now - last >= seconds


def clip_attachment(buffer, n_windows: int, sample_rate: int, label: str) -> dict:
    """Notifier.send kwargs attaching the last `n_windows` of buffered audio
    as a WAV, or {} if the buffer holds nothing. Encoding 15 s is a few ms of
    in-memory work, so it's fine on the audio thread; the upload itself
    happens on the sender thread."""
    windows = buffer.last(n_windows)
    if not windows:
        return {}
    return {"attachment": wav_bytes(np.concatenate(windows), sample_rate),
            "filename": f"{label}-{datetime.now():%Y%m%d-%H%M%S}.wav"}


class AlarmReporter:
    """Explains alarms: what was heard (for the alert and the log), and a
    follow-up once the sound has stopped. Called on the audio thread; only
    ever enqueues."""

    def __init__(self, config: dict, sender, clock=time.monotonic):
        self._window_seconds = config["audio"]["window_seconds"]
        self._sender = sender
        self._alerted = False  # the burst in progress has queued a smoke alert
        self._possible_cooldown = config["notification"]["cooldown_minutes"] * 60
        self._last_possible: float | None = None
        self._clock = clock

    def alert_message(self, metrics) -> str:
        """Text for the smoke alert, or "" for the default one. Never raises:
        a formatting bug must not be able to stop the alert itself."""
        try:
            e = metrics.episode
            if e is None:  # --test mode keeps no history
                return ""
            seconds = e.sound_windows * self._window_seconds
            return (f"{SMOKE_MESSAGE} Heard a {e.peak_hz:.0f} Hz tone: {e.hits} hits in "
                    f"{seconds:.0f} s, peak strength {e.peak_ratio:.0%}.")
        except Exception:
            logger.exception("Could not describe the alarm — sending the plain alert")
            return ""

    def alerted(self) -> None:
        self._alerted = True

    def window(self, metrics) -> None:
        """Call for every window, after the alert path."""
        if metrics.possible:
            self._possible(metrics.episode)
        if not metrics.ended:
            return
        alerted, self._alerted = self._alerted, False
        e = metrics.episode
        if not (e.confirmed or e.peak_hits >= metrics.confirm_needed):
            return
        seconds = e.sound_windows * self._window_seconds
        logger.warning("Alarm sound ended after %.1fs: %s, pattern %s",
                       seconds, e.describe(), e.pattern)
        if alerted:
            # Deliberately not "all clear": the alarm (or the mic) may have
            # failed, and the monitor can't see smoke.
            self._sender.send(
                message=f"The alarm sound is no longer heard; it lasted {seconds:.0f} s "
                        f"({e.hits} hits, peak {e.peak_ratio:.0%} at {e.peak_hz:.0f} Hz). "
                        "This does not mean it's safe: please check.",
                kind="stopped", title="Alarm sound stopped", tags="mute", priority="default",
            )


    def _possible(self, e) -> None:
        """Enough hits for an alarm but no three-beep pattern (require_t3).
        Still sent, as "high" rather than "urgent": not every smoke alarm
        uses that pattern, so silence here could hide a real one."""
        logger.warning("Possible alarm without three-beep pattern: %s, pattern %s",
                       e.describe(), e.pattern)
        now = self._clock()
        if not cooldown_elapsed(self._last_possible, now, self._possible_cooldown):
            logger.info("Possible alarm in cooldown — not sent")
            return
        self._last_possible = now
        self._sender.send(
            message=f"Alarm-like sound without the usual three-beep pattern: {e.hits} hits, "
                    f"peak {e.peak_ratio:.0%} at {e.peak_hz:.0f} Hz. Please check.",
            kind="possible", title="Possible smoke alarm", tags="warning,ear", priority="high",
        )


class NearMissReporter:
    """Handles a detector near-miss: log, record, optionally notify — at most
    once per `ambiguous_cooldown_minutes`, and never the urgent smoke alert.
    Called on the audio thread, so notifying only enqueues on the sender."""

    def __init__(self, config: dict, recorder, sender, clock=time.monotonic):
        ntf = config["notification"]
        self._cooldown = ntf.get("ambiguous_cooldown_minutes", 30) * 60
        self._notify = bool(ntf.get("notify_on_ambiguous", False))
        self._attach = bool(ntf.get("attach_on_ambiguous", False))
        self._window_seconds = config["audio"]["window_seconds"]
        self._sample_rate = config["audio"]["sample_rate"]
        self._recorder, self._sender, self._clock = recorder, sender, clock
        self._last: float | None = None

    def report(self, episode_windows: int, episode=None) -> bool:
        """Returns True if reported, False if suppressed by the cooldown."""
        now = self._clock()
        if not cooldown_elapsed(self._last, now, self._cooldown):
            logger.info("Near-miss in cooldown — not reported")
            return False
        self._last = now
        seconds = episode_windows * self._window_seconds
        detail = f" ({episode.describe()}, pattern {episode.pattern})" if episode else ""
        logger.warning("Near-miss: alarm-band burst over %.1fs did not confirm%s", seconds, detail)
        self._recorder.record_nearmiss(episode_windows)
        if self._notify:
            extra = {}
            if self._attach:
                # The burst plus 1 s before it (same span as the near-miss WAV).
                extra = clip_attachment(self._recorder.buffer, episode_windows + 2,
                                        self._sample_rate, "nearmiss")
            self._sender.send(
                message=f"Possible alarm sound ({seconds:.0f}s burst) that did not confirm.",
                kind="near_miss", title="Smoke monitor: near-miss", tags="ear", priority="default", **extra,
            )
        return True


def run(config_path: str = "config.toml", testing: bool = False, stop_event=None):
    config = load_config(config_path)
    detector = SmokeDetector(config, testing=testing)
    self_test_schedule = parse_schedule(config["notification"])
    self_test = SelfTest()
    notifier = Notifier(config)
    # Recent audio, shared by the recorder and clip attachments; filled (by
    # recorder.feed) only when one of them is enabled.
    audio_buffer = RollingBuffer(config)
    recorder = Recorder(config, buffer=audio_buffer)

    sample_rate = config["audio"]["sample_rate"]
    window_size = int(sample_rate * config["audio"]["window_seconds"])
    device = resolve_device(config["audio"].get("device", ""))

    # device_priority (ordered name substrings / indices) wins over the plain
    # `device` setting. Empty/absent list → unchanged behavior.
    priority = config["audio"].get("device_priority", []) or []

    def pick_device():
        """Resolve the device to open now and the fresh device list: the top
        `device_priority` match if any, else the plain `device` setting."""
        devs = sd.query_devices()
        if priority:
            picked = select_input_device(devs, priority)
            if picked is not None:
                return picked[0], devs
            logger.warning(
                "No device_priority entry %s matched an input device — falling back to %s",
                priority, describe_device(devs, device),
            )
        return device, devs

    current_device, devices = pick_device()

    cooldown_seconds = config["notification"]["cooldown_minutes"] * 60
    attach_on_alert = bool(config["notification"].get("attach_on_alert", False))
    alert_clip_windows = int(CLIP_MAX_SECONDS / config["audio"]["window_seconds"])

    window_seconds = config["audio"]["window_seconds"]
    hotplug_silence_seconds = config["audio"].get("hotplug_silence_seconds", 60)
    silence_windows_limit = int(hotplug_silence_seconds / window_seconds) if hotplug_silence_seconds > 0 else 0
    device_poll_seconds = config["audio"].get("device_poll_seconds", 30)

    audio_queue: queue.Queue[np.ndarray] = queue.Queue(maxsize=16)

    # Shared, coarse stream-health signals: the audio callback stamps when a
    # window last arrived; process_loop publishes the run of all-zero windows.
    # Single-writer each, read by the supervisor — GIL-atomic, no lock needed.
    class _Health:
        last_window_ts = None
        last_processed_ts = None
        consecutive_silent = 0
        device_desc = "not open yet"
        # Since the last heartbeat (the heartbeat reads and zeroes them; a lost
        # increment in that race is irrelevant for a daily summary).
        windows_processed = 0
        windows_total = 0  # never reset; the health-check ping diffs it
        peak_ratio = 0.0
        peak_at = None
        overflows = 0
        # Since the last hourly overflow log line.
        overflows_unlogged = 0

        @classmethod
        def reset(cls):
            cls.last_window_ts = cls.last_processed_ts = time.monotonic()
            cls.consecutive_silent = 0
            # Discard windows captured before the reconnect: up to `maxsize`
            # stale all-zero frames could otherwise be drained by process_loop
            # right after a reset and re-trip the hotplug silence limit on their
            # own (matters when it's tuned low, e.g. 5 s / 0.5 s windows → 10).
            try:
                while True:
                    audio_queue.get_nowait()
            except queue.Empty:
                pass

    health = _Health

    logger.info(
        "Starting smoke monitor | device=%s | window=%.1fs | freq=%d-%dHz%s",
        describe_device(devices, current_device),
        config["audio"]["window_seconds"],
        config["detection"]["freq_low_hz"],
        config["detection"]["freq_high_hz"],
        " | TESTING MODE" if testing else "",
    )

    def audio_callback(indata, frames, time_info, status):
        if status:
            if is_overflow_only(status):
                # Counted, summarised hourly by the supervisor and reported in
                # the heartbeat — a WARNING per overflow was 644 lines/97 days.
                health.overflows += 1
                health.overflows_unlogged += 1
            else:
                logger.warning("Audio status: %s", status)
        health.last_window_ts = time.monotonic()
        try:
            audio_queue.put_nowait(indata[:, 0].copy())
        except queue.Full:
            pass  # drop the window rather than block the audio thread

    silence_warn_after = int(10 / window_seconds)  # ~10s of pure silence

    def process_loop():
        silence_warned = False
        while True:
            samples = audio_queue.get()
            if samples is None:
                break
            try:
                # A muted or disconnected mic delivers exactly-zero samples; a live mic
                # always carries some noise/DC offset. Warn so silence isn't mistaken
                # for "all quiet" — otherwise a muted mic never alerts and looks healthy.
                # health.consecutive_silent is the single source of truth for the run
                # length: the supervisor zeroes it on reconnect, and we resume from
                # whatever it holds so a reconnect actually restarts the count (rather
                # than a stale local counter re-tripping the hotplug limit every cycle).
                if not np.any(samples):
                    if health.consecutive_silent == 0:
                        silence_warned = False  # fresh silent run (start or post-reconnect)
                    health.consecutive_silent += 1
                    if health.consecutive_silent >= silence_warn_after and not silence_warned:
                        logger.warning(
                            "Microphone appears muted or disconnected — %.0fs of pure "
                            "silence. No smoke alarm can be detected! Check the mic mute "
                            "(see README: Troubleshooting).",
                            health.consecutive_silent * window_seconds,
                        )
                        silence_warned = True
                else:
                    if silence_warned:
                        logger.warning("Microphone signal restored — resuming detection")
                    health.consecutive_silent = 0
                    silence_warned = False
                frame = samples.astype(np.float32)
                metrics = detector.analyze_window(frame)
                confirmed = metrics.confirmed
                health.windows_processed += 1
                health.windows_total += 1
                if metrics.ratio > health.peak_ratio:
                    health.peak_ratio = metrics.ratio
                    health.peak_at = datetime.now()
                # Record on enough hits, even if the three-beep check then says
                # no: those clips are the ones worth listening to.
                recorder.feed(frame, metrics.candidate)
                if confirmed:
                    # Enqueue only — delivery, retries and the cooldown live on the
                    # sender thread so this loop never waits on the network.
                    outcome = sender.smoke(message=alarm.alert_message(metrics))
                    if outcome == "queued":
                        alarm.alerted()
                        logger.warning("ALARM DETECTED — sending notification")
                        if attach_on_alert:
                            # A separate, lower-rank follow-up: the text alert
                            # always goes first and never waits on an upload.
                            clip = clip_attachment(audio_buffer, alert_clip_windows,
                                                   sample_rate, "alarm")
                            if clip:
                                sender.send(message="Audio from just before the alarm confirmed.",
                                            kind="clip", title="SMOKE ALARM — audio clip",
                                            tags="rotating_light,loud_sound", priority="high", **clip)
                    elif outcome == "cooldown":
                        logger.info("Alarm detected but in cooldown (%ds remaining)",
                                    sender.cooldown_remaining())
                # After the smoke path on purpose: nothing here may stand
                # between a confirmed window and the urgent alert.
                alarm.window(metrics)
                self_test.observe(metrics)
                if metrics.ambiguous:
                    near_miss.report(metrics.episode_windows, metrics.episode)
                # Stamped on success only: a detector failing on every window
                # goes "stuck" and gets the process restarted.
                health.last_processed_ts = time.monotonic()
            except Exception:
                # One bad window must not kill this thread: a dead worker used to
                # look healthy (the callback kept stamping last_window_ts).
                logger.exception("Error while processing an audio window — continuing")

    # Callers (tests, an embedding process) can pass their own event to shut the
    # worker threads and the stream supervisor down cleanly; __main__ relies on
    # KeyboardInterrupt instead and leaves this None.
    if stop_event is None:
        stop_event = threading.Event()
    sender = AlertSender(notifier, stop_event, cooldown_seconds).start()
    near_miss = NearMissReporter(config, recorder, sender)
    alarm = AlarmReporter(config, sender)

    def power_monitor_loop():
        watcher = PowerWatcher(config)
        ac = _read_ac_online()
        if ac is None:
            logger.warning("Power supply status unavailable — power loss monitoring disabled")
            return
        if _read_battery_percent() is None:
            logger.warning("Battery capacity unreadable (no BAT0/BAT1) — low-battery alerts disabled")
        for note in watcher.start(ac, time.monotonic()):
            sender.send(**note)
        while not stop_event.wait(30):
            ac = _read_ac_online()
            if ac is None:
                continue
            for note in watcher.step(ac, _read_battery_percent(), time.monotonic()):
                sender.send(**note)

    def health_snapshot(windows: int) -> dict:
        """Current health as heartbeat_status()/health_problems() stats."""
        last_ts = health.last_window_ts
        return {
            "device": health.device_desc,
            "windows": windows,
            "overflows": health.overflows,
            "peak_ratio": health.peak_ratio,
            "peak_at": health.peak_at,
            "silent": health.consecutive_silent >= silence_warn_after,
            "stalled": last_ts is None or time.monotonic() - last_ts > STREAM_STALL_SECONDS,
            "worker_alive": worker.is_alive(),
        }

    def healthcheck_loop():
        """Dead-man's switch: ping an external check (e.g. healthchecks.io)
        while healthy. The external service alerts when pings *stop* — the
        only way to hear about a dead laptop or a hung process."""
        url = os.environ.get("HEALTHCHECK_URL", "")
        if not url:
            return
        interval = config["notification"].get("healthcheck_interval_minutes", 5) * 60
        logger.info("Health check pings enabled every %.0fs", interval)
        last_total = health.windows_total
        while not stop_event.wait(interval):
            total = health.windows_total
            problems = health_problems(health_snapshot(total - last_total))
            last_total = total
            if problems:
                logger.warning("Health check ping skipped — degraded: %s", "; ".join(problems))
            else:
                sender.ping(url)

    def heartbeat_loop():
        notif = config["notification"]
        interval_hours = notif.get("heartbeat_interval_hours", 24)
        if interval_hours <= 0:
            return
        time_str = notif.get("heartbeat_time", "09:00")
        try:
            hh, mm = (int(p) for p in time_str.split(":")[:2])
        except ValueError:
            logger.error("Invalid heartbeat_time %r — expected HH:MM, heartbeat disabled", time_str)
            return

        now = datetime.now()
        first = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if first <= now:
            first += timedelta(days=1)
        wait = (first - now).total_seconds()
        logger.info("First heartbeat scheduled at %s (%.0fs from now)", first.strftime("%H:%M"), wait)

        interval = timedelta(hours=interval_hours)
        target = first
        while not wait_until(target, datetime.now, stop_event.wait):
            stats = health_snapshot(health.windows_processed)
            health.windows_processed = 0
            health.peak_ratio = 0.0
            health.peak_at = None
            health.overflows = 0
            title, message, priority, tags = heartbeat_status(stats)
            sender.send(kind="heartbeat" if title.endswith("OK") else "degraded",
                        message=message, title=title, tags=tags, priority=priority)
            logger.info("Heartbeat sent: %s", title)
            # max(): a clock stepped back right after a send must not hand us
            # the same slot again (double heartbeat).
            target = next_heartbeat(first, interval, max(datetime.now(), target))

    def self_test_loop():
        if self_test_schedule is None:
            return
        while True:
            due = next_self_test(datetime.now(), *self_test_schedule)
            logger.info("Next self-test reminder: %s", due.strftime("%Y-%m-%d %H:%M"))
            if wait_until(due, datetime.now, stop_event.wait):
                return
            if datetime.now() - due > SELF_TEST_MAX_LATE:
                # Woke from suspend long after the slot: don't ask at 3 a.m.
                logger.warning("Self-test reminder skipped: its time passed while suspended")
                continue
            run_self_test(self_test, sender.send, stop_event.wait)

    worker = threading.Thread(target=process_loop, daemon=True)
    worker.start()

    power_worker = threading.Thread(target=power_monitor_loop, daemon=True)
    power_worker.start()

    heartbeat_worker = threading.Thread(target=heartbeat_loop, daemon=True)
    heartbeat_worker.start()

    healthcheck_worker = threading.Thread(target=healthcheck_loop, daemon=True)
    healthcheck_worker.start()

    self_test_worker = threading.Thread(target=self_test_loop, daemon=True)
    self_test_worker.start()

    def open_stream(dev):
        return sd.InputStream(
            samplerate=sample_rate,
            blocksize=window_size,
            device=dev,
            channels=1,
            dtype="float32",
            latency="high",
            callback=audio_callback,
        )

    def supervise_stream():
        """Keep an input stream alive across device loss and hot-swaps.

        Replaces the old single `with sd.InputStream` block: on a lost device
        (stream error, a stall, or a long run of all-zero windows) it closes
        the stream, re-enumerates every few seconds, and reopens on the best
        available device; while healthy it re-checks `device_priority` every
        `device_poll_seconds` and switches to a higher-priority mic if one
        appeared. Every loss / recovery / switch sends a low-priority ntfy.
        """
        nonlocal current_device
        announced_loss = False
        last_overflow_log = time.monotonic()
        while not stop_event.is_set():
            stream = None
            try:
                stream = open_stream(current_device)
                # A `with stream:` block would call start() in __enter__, outside
                # this try — a device that opens but fails to start then killed
                # the process. Entering here gives it the open-failure retry path.
                stream.__enter__()
            except Exception as e:
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
                logger.error(
                    "Could not open/start input device %s: %s — retrying in %.0fs",
                    describe_device(sd.query_devices(), current_device), e, DEVICE_RETRY_SECONDS,
                )
                if not announced_loss:
                    sender.send(
                        message=f"Smoke monitor lost its microphone ({e}). Retrying…",
                        kind="device", title="Mic offline", tags="microphone,warning", priority="low",
                    )
                    announced_loss = True
                if stop_event.wait(DEVICE_RETRY_SECONDS):
                    break
                current_device, _ = pick_device()
                continue

            try:
                health.reset()
                reset_ts = health.last_window_ts
                confirmed_healthy = False
                desc = describe_device(sd.query_devices(), current_device)
                health.device_desc = desc
                logger.info("Listening on %s… press Ctrl+C to stop", desc)

                last_poll = time.monotonic()
                while not stop_event.is_set():
                    if stop_event.wait(1):
                        break
                    now = time.monotonic()
                    # First window on a fresh stream ⇒ the device really works;
                    # only then announce a recovery (avoids flapping on a device
                    # that opens but delivers nothing).
                    if not confirmed_healthy and health.last_window_ts != reset_ts:
                        confirmed_healthy = True
                        if announced_loss:
                            logger.warning("Input device recovered: %s", desc)
                            sender.send(
                                message=f"Smoke monitor microphone is back ({desc}).",
                                kind="device", title="Mic online", tags="microphone,white_check_mark",
                                priority="low",
                            )
                            announced_loss = False
                    if now - last_overflow_log >= OVERFLOW_SUMMARY_SECONDS:
                        last_overflow_log = now
                        if health.overflows_unlogged:
                            logger.info("Audio input overflows in the last %.0f min: %d",
                                        OVERFLOW_SUMMARY_SECONDS / 60, health.overflows_unlogged)
                            health.overflows_unlogged = 0
                    worker_state = worker_verdict(
                        worker.is_alive(), now, health.last_window_ts,
                        health.last_processed_ts, STREAM_STALL_SECONDS,
                    )
                    if worker_state != "ok":
                        logger.critical("Audio processing worker is %s — exiting so systemd restarts us",
                                        worker_state)
                        raise WorkerDied(worker_state)
                    verdict = diagnose_stream(
                        now, health.last_window_ts, health.consecutive_silent,
                        STREAM_STALL_SECONDS, silence_windows_limit,
                    )
                    if verdict != "ok":
                        logger.warning(
                            "Input device %s looks lost (%s) — reconnecting", desc, verdict,
                        )
                        if not announced_loss:
                            sender.send(
                                message=f"Smoke monitor lost its microphone ({verdict}). Reconnecting…",
                                kind="device", title="Mic offline", tags="microphone,warning", priority="low",
                            )
                            announced_loss = True
                        current_device, _ = pick_device()
                        break
                    if priority and now - last_poll >= device_poll_seconds:
                        last_poll = now
                        current_index = current_device if isinstance(current_device, int) else None
                        upgrade = better_device(sd.query_devices(), priority, current_index)
                        if upgrade is not None:
                            logger.info(
                                "Higher-priority input device available: %d %s — switching",
                                *upgrade,
                            )
                            sender.send(
                                message=f"Smoke monitor switched microphone to {upgrade[1]}.",
                                kind="device", title="Mic switched", tags="microphone", priority="low",
                            )
                            current_device = upgrade[0]
                            break
            finally:
                stream.__exit__(None, None, None)

    try:
        supervise_stream()
    except KeyboardInterrupt:
        logger.info("Stopped by user")
    finally:
        stop_event.set()
        # put_nowait + bounded join: a hung worker may have left the queue
        # full and will never pick up the sentinel.
        try:
            audio_queue.put_nowait(None)
        except queue.Full:
            pass
        worker.join(timeout=2)
        power_worker.join()
        heartbeat_worker.join()
        healthcheck_worker.join()
        self_test_worker.join()
        sender.join(timeout=5)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Smoke alarm audio monitor")
    parser.add_argument(
        "--config", default="config.toml", metavar="PATH",
        help="Path to config file (default: config.toml)",
    )
    parser.add_argument(
        "--test", action="store_true",
        help="Testing mode: notify on first detection event, skip confirmation window",
    )
    parser.add_argument(
        "--notify", nargs="?", const="smoke", choices=list(KINDS), metavar="KIND",
        help="Send a test notification immediately and exit. KIND (default smoke) "
             "uses that kind's priority/topic: " + ", ".join(KINDS),
    )
    parser.add_argument(
        "--debug", action="store_true",
        help="Log the per-window band energy ratio to diagnose detection",
    )
    parser.add_argument(
        "--play-tone", nargs="?", type=float, const=None, default=False,
        metavar="SECONDS",
        help="Play a synthetic T3 alarm tone through the speakers and exit "
             "(default 15s). Run against --test in another terminal for an "
             "end-to-end check without the real alarm.",
    )
    parser.add_argument(
        "--tone-hz", type=float, default=None, metavar="HZ",
        help="Frequency for --play-tone (default 3200)",
    )
    parser.add_argument(
        "--dashboard", action="store_true",
        help="Live tuning dashboard: per-window band ratio, dominant Hz, "
             "hit/miss and confirmation state in a terminal UI (needs `rich`). "
             "No notifications.",
    )
    parser.add_argument(
        "--replay", metavar="PATH",
        help="Run the detector offline over a WAV file and print the per-window "
             "metrics and final verdict. No stream, no notifications.",
    )
    parser.add_argument(
        "--calibrate", nargs="?", type=float, const=30.0, default=None, metavar="SECONDS",
        help="Listen for SECONDS (default 30) while you press the alarm's test "
             "button, then suggest detection settings. No notifications.",
    )
    parser.add_argument(
        "--calibrate-from", metavar="PATH",
        help="Like --calibrate, but analyse a saved WAV instead of the mic.",
    )
    args = parser.parse_args()
    load_dotenv()
    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)
    if args.replay:
        from replay import replay_file

        raise SystemExit(replay_file(args.replay, load_config(args.config)))
    elif args.calibrate is not None or args.calibrate_from:
        from calibrate import calibrate_from_file, calibrate_live

        cfg = load_config(args.config)
        raise SystemExit(calibrate_from_file(args.calibrate_from, cfg) if args.calibrate_from
                         else calibrate_live(args.calibrate, cfg))
    elif args.dashboard:
        from dashboard import run_dashboard

        run_dashboard(args.config)
    elif args.play_tone is not False:
        from tone import DEFAULT_HZ, DEFAULT_SECONDS, play_tone

        seconds = args.play_tone if args.play_tone is not None else DEFAULT_SECONDS
        freq = args.tone_hz if args.tone_hz is not None else DEFAULT_HZ
        logger.info("Playing %.0f Hz T3 tone for %.1fs…", freq, seconds)
        play_tone(freq_hz=freq, duration_seconds=seconds)
        logger.info("Tone finished")
    elif args.notify:
        config = load_config(args.config)
        ok = Notifier(config).send("Test notification from smoke-monitor", kind=args.notify,
                                   **({} if args.notify == "smoke" else {
                                       "title": f"Test: {args.notify}", "tags": "test_tube",
                                       "priority": "default"}))
        raise SystemExit(0 if ok else 1)
    else:
        run(config_path=args.config, testing=args.test)
