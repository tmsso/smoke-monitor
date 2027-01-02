# Manual test sheet — false-alarm batch (2027-01-01)

Covers what pytest and CI can't: the real alarm, mic, phone and ntfy server.
Everything else is covered by `pytest tests/` and the PR notes for #39–#44.
Report results by case ID.

Prereq: the chain is merged and deployed, and `config.local.toml` has
`[recording] enabled = true`. Warn anyone at home before RA-1.

Recordings are room audio: never commit or share them.

---

## LC — local settings

**LC-1 — recording is on through the local file**
1. `git status --short` → empty.
2. `journalctl -u smoke-monitor -n 20 --no-pager` → `Settings overridden by
   config.local.toml: recording.enabled`, `Event recorder on`, `Next self-test
   week …`, no traceback.

## RA — real alarm (this is O-3)

**RA-1 — the real alarm is detected**
1. With the alarm in its usual place, hold its test button for ~15 s.
2. **Expect:** an urgent "SMOKE ALARM" push with pitch, hits and strength;
   ~8 s after the sound stops, a normal "Alarm sound stopped" push.
3. **Expect:** a new `recordings/*-hit.wav` in which you hear the alarm.

**RA-2 — calibrate from that recording**
1. `.venv/bin/python monitor.py --calibrate-from recordings/<file>-hit.wav`
2. **Expect:** a pitch, "already covers it", and a three-beep yes/no.
   Report the whole output; it decides D-14. Don't change settings yet.

**RA-3 (only if RA-2 says three-beep: yes) — with the check on**
1. Add `[detection]` / `require_t3 = true` to `config.local.toml`, restart, and
   repeat RA-1 after the 10 min cooldown.
2. **Expect:** still an urgent "SMOKE ALARM", possibly a few seconds later. If you
   get only "Possible smoke alarm", turn `require_t3` off again and report it.

## ST — self-test

**ST-1 — reminder, press, passed** (test week: from the first Saturday of Jan,
Mar, May, …; daily reminder at 11:00)
1. Any time that week, hold the test button for ~15 s (RA-1 counts too).
2. **Expect:** the urgent alert, then "Alarm sound stopped", then "Self-test
   passed" with the pitch. No reminder the next day.

**ST-2 (optional) — too short**
1. Before passing ST-1, press for only ~5 s.
2. **Expect:** "Not counted as a self-test", if it was long enough to be detected.

## NK — priority and topic per kind (optional)

**NK-1 — routine messages on a second topic**
1. Set up README "Priority and topic per kind" and subscribe to the new topic.
2. `.venv/bin/python monitor.py --notify heartbeat` → arrives on the new topic.
3. `.venv/bin/python monitor.py --notify` → arrives, urgent, on the main topic.
