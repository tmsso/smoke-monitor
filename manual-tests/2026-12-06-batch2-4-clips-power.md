# Manual test sheet — Batch 2 (near-miss, clips) + Batch 4 (power) (2026-12-06)

Covers what pytest and CI can't: the real phone, the ntfy.sh server, the
real mic and speakers, and the laptop's power supply. Everything else is
covered by `pytest tests/` (142 tests, also in CI) and the PR notes for
#32–#37. Report results by case ID.

Prereq: the chain is merged and deployed (`git pull --ff-only` in the live
checkout, then `sudo systemctl restart smoke-monitor`). Cases marked
**(config)** need a temporary `config.toml` change + restart; revert after.

Never paste raw journal output anywhere public. Clips are room audio:
delete test WAVs from `recordings/` when done.

---

## NM — near-miss

**NM-1 — one T3 group is a near-miss, not an alarm**
1. Terminal A: `journalctl -u smoke-monitor -f`.
2. Terminal B, near the mic: `.venv/bin/python monitor.py --play-tone 2.5`
   (one group of three beeps).
3. **Expect:** ~8–10 s after the beeps, a WARNING `Near-miss: alarm-band burst
   over …s did not confirm`. No smoke alert on the phone.

**NM-2 — cooldown**
1. Repeat NM-1 within 30 min.
2. **Expect:** `Near-miss in cooldown — not reported` (INFO), nothing else.

**NM-3 — full alarm is not a near-miss**
1. `--play-tone 20` near the mic.
2. **Expect:** the urgent smoke alert; no `Near-miss` line afterwards.

**NM-4 (config) — near-miss WAV**
1. `[recording] enabled = true`, restart, run NM-1 again (after the cooldown).
2. **Expect:** `recordings/<stamp>-nearmiss.wav`; playing it, you hear the three beeps.

## CL — clip attachments (config: turn on, then back off)

**CL-1 (config) — near-miss push with a clip**
1. `notify_on_ambiguous = true`, `attach_on_ambiguous = true`, restart, run NM-1.
2. **Expect:** a normal-priority "Smoke monitor: near-miss" push **with its
   text** ("Possible alarm sound (…s burst) that did not confirm.") *and* an
   attached `nearmiss-….wav`. (ntfy's docs don't explicitly confirm that
   message text shows alongside a file upload — this case checks it.)
3. Tap the attachment. **Expect:** the phone plays the clip and you hear the beeps.

**CL-2 (config) — smoke alert, then a clip follow-up**
1. `attach_on_alert = true`, restart, `--play-tone 20`.
2. **Expect:** the urgent "SMOKE ALARM" push first; then a high-priority
   "SMOKE ALARM — audio clip" with `alarm-….wav` that plays ~15 s ending at confirmation.

**CL-3 — clips expire**
1. After CL-1/CL-2, open the attachment again 3+ hours later.
2. **Expect:** gone / not downloadable (ntfy.sh deletes attachments after 3 h).

**CL-4 — back to defaults**
1. Revert `config.toml` (`git diff config.toml` empty), restart.
2. **Expect:** NM-1 gives only the log line, no push.

## PW — power (Batch 4)

**PW-1 — unplug / replug: exactly two pushes**
1. Unplug the charger; wait ≥ 30 s. **Expect:** "POWER ALERT — Laptop lost AC power!".
2. Replug; wait ≥ 30 s. **Expect:** low-priority "Power restored".

**PW-2 — no orphan "restored" inside the cooldown**
1. Within 30 min of PW-1, unplug and replug again (≥ 30 s each).
2. **Expect:** no push at all (the loss is in cooldown, so no restore either).

**PW-3 (optional, takes hours) — low battery**
1. Unplug and let it discharge.
2. **Expect:** "LOW BATTERY" at ≤ 20 % (high), ≤ 10 % (urgent), ≤ 5 % (urgent);
   one each. Plug in before 5 % if you prefer, and report how far you got.
