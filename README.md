# smoke-monitor

Listens to a microphone for smoke alarm sounds and sends a push notification via [ntfy.sh](https://ntfy.sh).

Runs as a systemd service on an always-on PC. Conservative detection: requires 5 of the last 16 0.5s audio windows (8 s) to show dominant energy in the 3000–3600 Hz band before alerting — enough to catch a standard T3 alarm cadence at any timing. Alerts are sent from a background thread and retried with backoff until delivered; a 10-minute cooldown starts once one gets through.

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Edit .env — set NTFY_TOPIC to your private ntfy topic
```

**List available audio devices:**
```bash
python -c "import sounddevice; print(sounddevice.query_devices())"
```

**Picking a microphone.** Set `device` in `config.toml [audio]` to a name substring
or index for a fixed mic. For a mic that isn't always connected (e.g. a USB mic),
use `device_priority` instead — an ordered list of name substrings / indices, tried
in order, first connected match wins:

```toml
[audio]
device_priority = ["USB", "default"]   # USB mic if present, else system default
```

`device_priority` is checked before `device`; an empty list falls back to `device`.
The chosen device name and index are logged at startup.

**Hotplug recovery.** The audio stream runs under a supervisor: if the mic stops
delivering audio (unplugged, driver hiccup) or delivers only pure silence for
`hotplug_silence_seconds` (default 60), the stream is closed and reopened on the
best available device. While running, `device_priority` is re-checked every
`device_poll_seconds` (default 30) so plugging in a higher-priority mic switches
over without a restart. Every loss, recovery, and switch sends a low-priority
ntfy notification. Set `hotplug_silence_seconds = 0` to disable the silence
trigger (a full stall is still detected).

**Run manually:**
```bash
python monitor.py            # .env is loaded automatically
python monitor.py --debug    # also log the per-window band energy ratio
python monitor.py --test     # fire on a single detected window (skip confirmation)
python monitor.py --notify   # send one test notification and exit
```

**Test without the real alarm.** `--play-tone` plays a synthetic 3200 Hz T3
alarm pattern through the speakers, then exits — no stream, no notifications:

```bash
python monitor.py --play-tone            # 15 s at 3200 Hz
python monitor.py --play-tone 30         # 30 s
python monitor.py --play-tone --tone-hz 2900
```

Run it in one terminal against `python monitor.py --test` in another for an
end-to-end check through the actual mic. `--test` fires on a single in-band
window. A non-`--test` run needs 5 hits in the last 16 windows; a T3 cadence
(`--play-tone`) scores at least 6/16 however the beeps line up with the 0.5 s
windows, so a full run confirms it within ~8–12 s.

**Live tuning dashboard.** `--dashboard` shows a terminal UI (needs `rich`;
works over SSH), refreshed per window: the band-energy ratio as a meter with
the threshold marked, dominant frequency, per-window hit/miss, the rolling
confirmation state (`hits/seen, need N`), the active input device and the
input-overflow count. No notifications — a tuning aid, not a run mode.

```bash
python monitor.py --dashboard
# in another terminal, drive it:
python monitor.py --play-tone 30
```

**Replay a recording.** `--replay path.wav` runs the detector over a saved WAV
(e.g. one written by the event recorder) and prints the per-window band ratio,
dominant frequency and hit/miss, then whether the alarm would have fired — no
stream, no notifications. The WAV's sample rate must match `[audio] sample_rate`
(no resampling). Edit `energy_ratio_threshold` / the band in `config.toml` and
re-run to see a tuning change land:

```bash
python monitor.py --replay recordings/20260904-143012-hit.wav
```

**Calibrate to your alarm.** `--calibrate [seconds]` (default 30) listens while
you press the alarm's test button, then prints the strongest frequency bands,
suggested `[detection]` settings, and whether it heard the three-beep pattern.
With recording on it also saves the audio. Or analyse a recording you already
have:

```bash
python monitor.py --calibrate
python monitor.py --calibrate-from recordings/20260904-143012-hit.wav
```

It only prints suggestions; put the ones you want in `config.local.toml`. If
it can't open the mic because the service is using it, use `--calibrate-from`.

## Local settings

Don't edit `config.toml` for one machine: a locally modified tracked file can
make `git pull` refuse to run. Put only the keys you want to change in
`config.local.toml` next to it (git-ignored, same layout):

```toml
[recording]
enabled = true
```

It applies to the service and every command-line mode. The startup log lists the
overridden key names, and warns about keys `config.toml` doesn't have (usually
a typo). Restart the service after a change.

## Event recording

Set `[recording] enabled = true` in `config.toml` to save a WAV around every
confirmed detection. Each clip includes `pre_seconds` of audio from *before*
the alarm confirmed (a rolling in-memory pre-buffer) plus `post_seconds` after:

```toml
[recording]
enabled = false
dir = "recordings"        # created on first write; git-ignored
max_files = 50            # oldest files past this are deleted
pre_seconds = 5
post_seconds = 10
```

Files are named `YYYYmmdd-HHMMSS-hit.wav` (mono, 16-bit, `sample_rate` Hz). A
sustained alarm produces one file, not one per window — a new clip only starts
once confirmation has dropped and re-triggered. When `enabled = false` nothing
is written (audio is only buffered in memory if a clip attachment below is on).

## What an alarm tells you

The smoke alert says what was heard: pitch, number of half-second hits and peak
strength (the share of sound energy in the alarm band). When the sound has been
gone for about 8 s, a normal-priority **"Alarm sound stopped"** push says how
long it lasted. That is *not* an all-clear: an alarm can also go quiet because
it failed. Always check.

The log adds the hit pattern (`X` = hit, `.` = miss, one per window), e.g.
`pattern X..X...X.X..X`. A real three-beep alarm shows dense, regular groups;
scattered `X`s suggest unrelated sounds. The heartbeat shows when the day's
loudest alarm-band moment happened.

### Three-beep check

Most standard smoke alarms beep in groups of three ("T3"). With
`[detection] require_t3 = true`, the urgent alert also needs that pattern, which
filters out whistles, steady beeps and scattered squeaks. It adds up to a few
seconds, because a whole group has to be heard first.

**Not every alarm uses this pattern**, older and European models especially. So:

1. Record your own alarm (turn on recording, press its test button).
2. Run `python monitor.py --replay recordings/<file>-hit.wav`.
3. Turn the check on only if it prints `three-beep pattern: yes`.

A sound that has enough hits but no pattern still sends a high-priority
"Possible smoke alarm" push within about 8 s. With the check off, every
alarm is urgent as before, and the log still shows the pattern verdict.

## Near-misses and audio clips

A **near-miss** is a burst of alarm-band sound that got close to an alarm
(`[detection] ambiguous_windows = 3` hits) but never confirmed. It's reported
once the burst has fully passed (up to ~8 s after the last beep): a log line,
plus `YYYYmmdd-HHMMSS-nearmiss.wav` when recording is on. At most one per
`ambiguous_cooldown_minutes`. Set `ambiguous_windows = 0` to turn it off.

```toml
[notification]
ambiguous_cooldown_minutes = 30
notify_on_ambiguous = false   # push a "near-miss" notification (normal priority)
attach_on_alert = false       # follow-up push with a ≤15 s clip after a smoke alert
attach_on_ambiguous = false   # attach the clip to near-miss pushes
```

Near-miss pushes are off by default: everyday noise sometimes crosses the
detection threshold, so check the log lines (or recordings) for a while before
turning them on.

**Privacy — read before enabling attachments.** A clip is up to 15 s of room
audio, uploaded to the ntfy server. Anyone who knows (or guesses) the topic
can download it until the server deletes it (3 hours on ntfy.sh). Use a
high-entropy topic (or an access token, `NTFY_TOKEN`), and tell the people
who live there that alarm-like sounds may be sent off the device. If an
upload fails, the text notification is sent without the clip.

## Install as systemd service

First edit `User=` in `smoke-monitor.service` to the account that owns the
checkout. The unit is sandboxed (`ProtectSystem=strict`,
`ProtectHome=read-only`, …): the service can read its checkout but write only
to `recordings/`, so create that directory before installing.

The unit is a template: its paths use `%h`, which in a *system* unit means
root's home, not the `User=` account's ([systemd.unit](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html#Specifiers)).
Copied as-is the service can't find its checkout, and the `-` on
`ReadWritePaths` silently drops the recordings exception. So render `%h` to
your home while installing — run this as that account, not under `sudo`
(sudo would make `$HOME` root's):

```bash
mkdir -p recordings && chmod 700 recordings
sed "s#%h#$HOME#g" smoke-monitor.service | sudo tee /etc/systemd/system/smoke-monitor.service >/dev/null
systemd-analyze verify /etc/systemd/system/smoke-monitor.service
sudo systemctl daemon-reload
sudo systemctl enable --now smoke-monitor
sudo journalctl -u smoke-monitor -f
```

## Phone setup

1. Install the [ntfy app](https://ntfy.sh) on your phone
2. Subscribe to the topic you set as `NTFY_TOPIC` in `.env` — use a long random
   string: ntfy.sh topics have no password, the name is the only secret
3. Optional, stronger: reserve the topic with an ntfy account (or self-host ntfy
   with access control) and put an access token in `.env` as `NTFY_TOKEN`. The
   monitor then sends `Authorization: Bearer <token>` on every request, so
   knowing the topic name is no longer enough to read or fake alerts.

The topic never appears in the service log: request URLs are not logged.

### Priority and topic per kind

Each push has a kind, and each kind can have its own priority, tags and topic.
With routine messages on a second topic, the phone can use a different sound for
them, or mute them overnight, without touching the smoke alert:

```toml
# config.local.toml
[notification.style.heartbeat]
priority = "min"
topic_env = "NTFY_TOPIC_ROUTINE"
[notification.style.device]
topic_env = "NTFY_TOPIC_ROUTINE"
```

Put the topic itself in `.env` (`NTFY_TOPIC_ROUTINE=…`, high-entropy like the main
one) and subscribe to it on the phone. Check a kind with
`python monitor.py --notify heartbeat`.

| Kind | What it is |
|---|---|
| `smoke`, `clip` | the urgent alert; its audio clip |
| `possible` | alarm-like sound without the three-beep pattern |
| `stopped`, `near_miss` | alarm sound gone; burst that didn't reach an alarm |
| `self_test`, `self_test_failed` | reminder, "passed" and "not counted"; "alarm NOT heard" |
| `power`, `power_restored`, `battery` | AC lost; AC back; low battery (all levels) |
| `heartbeat`, `degraded` | daily OK; heartbeat reporting a problem |
| `device` | microphone lost, back or switched |

Keys: `priority`, `tags`, `topic_env` (or `topic`, in `config.local.toml` only),
and `token_env` for a topic with its own access token. A misspelt kind, key or
priority stops the monitor at startup; an unset env var falls back to the main
topic with a warning, so no alert is lost.

## Tuning

If the alarm is missed or false positives occur, adjust in `config.toml`:

- `energy_ratio_threshold` — lower = more sensitive, higher = more conservative
- `freq_low_hz` / `freq_high_hz` — narrow to match your detector's exact frequency
- `confirm_windows` / `confirm_out_of` — raise both for more confirmation required

## Power alerts

On a laptop, the monitor watches `/sys/class/power_supply`:

- **AC lost** — "POWER ALERT", at most one per `power_loss_cooldown_minutes`
  (also sent at startup if running on battery).
- **AC restored** — a low-priority "Power restored", only after a loss alert
  was sent, so the two always come in pairs.
- **Low battery** — while on battery, one alert at `low_battery_percent`
  (default 20, high priority), then at 10 % and 5 % (urgent), once each per
  discharge. Set `low_battery_percent = 0` to turn it off. Reads `BAT0`
  (`BAT1` as fallback); with no battery the feature disables itself.

## Heartbeat

The monitor sends a daily low-priority "still alive" notification so silence is never mistaken for normal operation. Configure in `config.toml`:

```toml
[notification]
heartbeat_interval_hours = 24   # set to 0 to disable
heartbeat_time = "09:00"        # first heartbeat fires at or after this local time
```

Subsequent pings stay anchored to that local time (every `heartbeat_interval_hours` from the first, no drift, unaffected by DST). Setting `heartbeat_time` prevents overnight notifications when the service (re)starts.

The heartbeat reports what it actually saw since the previous one: the mic in use, windows analysed, peak band ratio and audio input overflows. If anything is wrong (processing worker dead, no audio arriving, mic delivering pure silence, nothing analysed) it arrives as **"Smoke Monitor DEGRADED"** at default priority instead of "OK". Note the heartbeat can't report a dead laptop — that's what an external check is for.

Audio input overflows (dropped audio blocks) are counted rather than logged one by one; a summary line appears in the log at most once an hour.

## Self-test week

From the first Saturday of every second month (January, March, …) you have a
week to test the smoke alarm, whenever it suits you. A push reminds you daily at
11:00 until a test is heard: hold the alarm's test button for about 15 seconds.
It's the only check of the whole chain, from the alarm itself to your phone.

- An alarm sound of 10–60 seconds counts: you get "Self-test passed" with the
  strength and pitch heard, and the reminders stop.
- Shorter could be a stray squeak and longer could be a real alarm, so neither
  counts; a push says so.
- No test by the end of the week: a high-priority "alarm NOT heard".

Detection is never paused or muted: **you still get the real urgent alert**, and
that's part of the test. The monitor can't tell a test from a short real alarm,
so if nobody pressed the button, take it seriously even if it says "passed".

A restart mid-week carries on where it was; the pass is remembered in
`recordings/self-test-passed.txt`. If the laptop is off or asleep at 11:00, that
day's reminder is skipped.

Settings in `[notification]` (put changes in `config.local.toml`):

| Setting | Default | Allowed |
|---|---|---|
| `self_test_interval_months` | 2 | 0 (off), 1, 2, 3, 4, 6, 12 |
| `self_test_time` | `"11:00"` | HH:MM, daily reminder |
| `self_test_days` | 7 | 1–21 |
| `self_test_min_seconds` | 10 | 3–60 |
| `self_test_max_seconds` | 60 | 10–300, at least 10 above the minimum |

## Dead-man's switch (optional)

A heartbeat can't tell you the laptop died — it just stops arriving. For that,
use an external check that alerts when pings *stop*:

1. Create a free check at [healthchecks.io](https://healthchecks.io) (or any
   compatible service / self-hosted instance). Period 5 minutes, grace e.g.
   15 minutes.
2. In the check's integrations, enable a notification **to your phone** (e.g.
   its ntfy, email or app integration) — that alert is what you're buying.
3. Put the check's ping URL in `.env`: `HEALTHCHECK_URL=https://hc-ping.com/…`
   and restart the service.

The monitor then GETs the URL every `healthcheck_interval_minutes` (default 5)
**only while healthy** — a dead worker, a stalled or silent mic, or no audio
analysed skips the ping, so the external check fires for those too. The URL
is a secret (anyone holding it can keep the check green), so it's never
logged, and the ntfy token is never sent with it. Unset = feature off.

## Troubleshooting

**The alarm never triggers / no hits even when beeping at the mic.**

First check the mic is actually capturing audio. Run with `--debug` and watch the
per-window band ratio — it should jump toward 1.0 when the alarm sounds:

```bash
sudo systemctl stop smoke-monitor        # release the mic
python monitor.py --debug --test         # --test fires on a single hit
```

- **`ratio` rises when you beep** → the mic works; a real (sustained) alarm will
  confirm. Short test chirps are filtered by design (needs ~2.5s of tone within 8s).
- **`ratio` stays ~0** → the mic is delivering silence. See below.

**Microphone muted (delivers pure silence).** A muted mic returns exactly-zero
samples, so detection is impossible. The monitor now logs a loud warning after
~10s of pure silence: `Microphone appears muted or disconnected`. On laptops the
mic-mute is a codec-level `Capture Switch`; without a desktop environment the
mic-mute key has no handler, so the switch can stay muted (the mic-mute LED stays
lit). Confirm and fix with ALSA:

```bash
# Confirm silence — RMS/peak of 0.0 means muted or dead:
python -c "import numpy as np, sounddevice as sd; r=sd.rec(32000,samplerate=16000,channels=1); sd.wait(); print('peak', float(np.max(np.abs(r))))"

# Fix (requires alsa-utils):
sudo apt install -y alsa-utils
amixer -c 0 sset Capture cap        # unmute + enable capture
amixer -c 0 sset Capture 80%        # sane capture level
sudo alsactl store                  # persist across reboots
```
