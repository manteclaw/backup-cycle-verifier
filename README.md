# backup-cycle-verifier

Refuse to call a backup cycle "good" because the job exited 0.

After each scheduled backup run, this verifier checks the destination's
**object count actually grew** versus the last verified snapshot (or, on
a no-change cycle, that the count **matches the source manifest**). A
completion line in a log is not evidence; a count is.

```
verify ── count grew / matches manifest ──> GOOD (new baseline, silent)
  │
  └─ no growth / marker missing ──> relaunch the backup command ONCE
                                        │
                          recovered ────┴──── still bad
                          (silent)              │
                                          ALERT (once per cycle)
```

## Why

Written after a production backup guard caught, in one morning: a cycle
that "ran" but wrote nothing (a log-race made it look finished), and a
transient sync error that a scheduler would have reported as success.
The cycle that finally counted was the one whose destination object
count was *read back and compared* — verified, not assumed. Exit 0 ≠ backed up.

## Usage

```bash
# 1. record the baseline once
python3 cycle_verifier.py snapshot --config config.json

# 2. after every scheduled backup run
python3 cycle_verifier.py verify --config config.json
echo $?   # 0 = good/recovered, 1 = second failure (alert fired)

# 3. prove the state machine end-to-end with no real storage
python3 cycle_verifier.py demo
```

Config (`config.example.json`) — the destination is a **required**
value with **no default**; nothing about any real backup is baked in:

| key | meaning |
|---|---|
| `list_command` | argv whose stdout contains the destination object count (`rclone size --json`, an S3 listing counter, a bare integer, …) |
| `backup_command` | argv for the one allowed relaunch (optional; without it a failed verify alerts immediately) |
| `completion_log` / `completion_marker` | optional log file that must contain the marker for a cycle to count |
| `expected_count` | optional: a no-growth cycle is GOOD if the count equals this (source-manifest match) |
| `state_file` / `history_file` | JSON state + JSONL verdict history |
| `alert_command` / `alert_webhook` | second-failure hooks, both **off by default**; the command gets the message in `$BACKUP_ALERT_MESSAGE` |

Rules the state machine enforces:

- **exactly one** automatic relaunch per cycle — never a retry loop;
- a recovered cycle is **silent** — no alert fatigue for transient errors;
- the alert fires **once per cycle**, only after the relaunch also fails;
- a new cycle id (default: the date) resets attempts, relaunch, and the
  alerted flag — yesterday's failure never suppresses today's alert.

## Tests

```bash
python3 tests/test_cycle_verifier.py   # includes the demo-mode end-to-end run
```

Covered: count parsing (bare int, JSON, rclone text), growth passes,
zero-growth relaunches and recovers silently, double failure alerts
exactly once, manifest-match counts as good, a missing completion
marker fails even when the count grew.

## Limits

- Object-count growth proves *something* landed, not that every object
  is intact — pair it with periodic restore drills / checksum audits.
- A destination where old objects are pruned as new ones arrive can
  legitimately show zero net growth; use `expected_count` (manifest
  match) for those, or a count command that reports bytes + objects.
- The relaunch runs your backup command as-is; making the backup itself
  idempotent is your backup's job.

## License

MIT
