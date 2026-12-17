#!/usr/bin/env python3
"""Verify a backup cycle actually landed — exit 0 is not proof.

After a scheduled backup run, this verifier checks the destination's
object count against the last verified snapshot:

  * count GREW (or matches the expected count from a source manifest)
        -> cycle is GOOD; the new count becomes the verified baseline.
  * count did not grow / backup log lacks its completion marker
        -> cycle FAILED. Exactly ONE automatic relaunch of the backup
           command is allowed per cycle; a recovered cycle stays silent.
  * the relaunch also fails verification
        -> SECOND FAILURE: fire the alert hook (command and/or webhook,
           both OFF unless configured) and record it — once per cycle.

State (last verified count, per-cycle attempts, relaunch flag,
second-failure-reported flag) lives in a JSON state file; every verdict
is appended to a JSONL history file.

Commands:
  snapshot   record the current destination count as the baseline
  verify     run one verification pass for the current cycle
             (cycle id defaults to the current date; override --cycle)
  demo       end-to-end self-test against a fake destination in a temp
             dir: good cycle, failed cycle + relaunch recovery, and a
             double failure that alerts. No real storage involved.

The destination count comes from a configurable list command whose
stdout is parsed for a total (rclone size --json, an S3 listing counter,
a plain integer — see parse_count). Bucket/target is REQUIRED config
with no default: nothing about any real backup is baked in.

Config file (JSON) or equivalent CLI flags:
  list_command     argv list; stdout must contain the object count
  backup_command   argv list for the one allowed relaunch (optional)
  completion_log   optional log file that must contain completion_marker
  completion_marker  e.g. "Backup complete."
  expected_count   optional int: a no-growth cycle is GOOD if the count
                   equals this (source-manifest match)
  state_file, history_file
  alert_command    argv list run on second failure (optional)
  alert_webhook    URL POSTed a JSON alert on second failure (optional)

Exit codes: 0 = cycle good/recovered, 1 = second failure (alerted),
2 = config/usage error.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request

DEFAULT_STATE = {
    "last_verified_count": None,
    "last_verified_at": None,
    "cycle_id": None,
    "cycle_attempts": 0,
    "cycle_relaunch_used": False,
    "second_failure_reported": False,
    "cycle_status": None,
}


# ---------------------------------------------------------------- counts

def parse_count(text):
    """Pull an object count out of a list command's stdout.

    Accepts: a bare integer; JSON with total_objects / objects /
    count keys (possibly nested); rclone size text ("Total objects: N").
    """
    text = (text or "").strip()
    if not text:
        raise ValueError("empty list-command output")
    if re.fullmatch(r"\d+", text):
        return int(text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = None
    if data is not None:
        found = _find_count(data)
        if found is not None:
            return found
    m = re.search(r"[Tt]otal objects:\s*([\d,]+)", text)
    if m:
        return int(m.group(1).replace(",", ""))
    m = re.search(r"\bobjects?\b\D{0,20}?([\d,]{2,})", text)
    if m:
        return int(m.group(1).replace(",", ""))
    raise ValueError("could not parse an object count from list output")


def _find_count(data):
    keys = ("total_objects", "totalObjects", "objects", "object_count", "count")
    if isinstance(data, dict):
        for k in keys:
            v = data.get(k)
            if isinstance(v, int):
                return v
            if isinstance(v, str) and v.isdigit():
                return int(v)
        for v in data.values():
            found = _find_count(v)
            if found is not None:
                return found
    if isinstance(data, list):
        for v in data:
            found = _find_count(v)
            if found is not None:
                return found
    return None


def run_command(argv, timeout=3600):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def destination_count(cfg):
    if not cfg.get("list_command"):
        raise ValueError("config requires list_command (no default target exists)")
    res = run_command(cfg["list_command"], timeout=cfg.get("list_timeout_s", 600))
    if res.returncode != 0:
        raise RuntimeError("list command failed (%d): %s"
                           % (res.returncode, (res.stderr or res.stdout)[:300]))
    return parse_count(res.stdout)


# ---------------------------------------------------------------- state

def load_state(path):
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
        merged = dict(DEFAULT_STATE)
        merged.update(state)
        return merged
    return dict(DEFAULT_STATE)


def save_state(path, state):
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, path)


def append_history(path, record):
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


# ---------------------------------------------------------------- alerts

def fire_alert(cfg, message):
    """Run the configured alert hooks. Returns list of hooks fired."""
    fired = []
    if cfg.get("alert_command"):
        env = dict(os.environ, BACKUP_ALERT_MESSAGE=message)
        run_command_env(cfg["alert_command"], env)
        fired.append("command")
    if cfg.get("alert_webhook"):
        req = urllib.request.Request(
            cfg["alert_webhook"],
            data=json.dumps({"text": message, "source": "backup-cycle-verifier"}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=30):
            pass
        fired.append("webhook")
    return fired


def run_command_env(argv, env, timeout=300):
    return subprocess.run(argv, capture_output=True, text=True,
                          timeout=timeout, env=env)


# ---------------------------------------------------------------- verify

def completion_ok(cfg):
    log = cfg.get("completion_log")
    if not log:
        return True
    marker = cfg.get("completion_marker", "Backup complete.")
    try:
        with open(log, encoding="utf-8", errors="replace") as f:
            return marker in f.read()
    except OSError:
        return False


def cycle_is_good(cfg, count, state):
    if not completion_ok(cfg):
        return False, "completion marker missing from backup log"
    baseline = state.get("last_verified_count")
    if baseline is None:
        return True, "baseline snapshot (no prior verified count)"
    if count > baseline:
        return True, "object count grew %d -> %d" % (baseline, count)
    expected = cfg.get("expected_count")
    if expected is not None and count == expected:
        return True, "object count matches source manifest (%d)" % count
    return False, "object count did not grow (%d -> %d)" % (baseline, count)


def verify_cycle(cfg, cycle_id, now=None):
    """One verification pass. Returns (status, detail) where status is
    'good' | 'recovered' | 'failed_first' | 'failed_second'."""
    now = now or time.strftime("%Y-%m-%dT%H:%M:%S%z")
    state = load_state(cfg.get("state_file"))
    if state.get("cycle_id") != cycle_id:
        state.update({"cycle_id": cycle_id, "cycle_attempts": 0,
                      "cycle_relaunch_used": False,
                      "second_failure_reported": False, "cycle_status": None})
    state["cycle_attempts"] += 1

    try:
        count = destination_count(cfg)
        good, detail = cycle_is_good(cfg, count, state)
    except Exception as exc:
        count, good, detail = None, False, "count check failed: %s" % exc

    record = {"ts": now, "cycle": cycle_id, "count": count, "detail": detail}

    if good:
        state.update({"last_verified_count": count, "last_verified_at": now,
                      "cycle_status": "good"})
        record["verdict"] = "good"
        append_history(cfg.get("history_file"), record)
        save_state(cfg.get("state_file"), state)
        return ("good" if state["cycle_attempts"] == 1 else "recovered"), detail

    # failed verification — one relaunch per cycle, then verify once more
    if not state["cycle_relaunch_used"] and cfg.get("backup_command"):
        state["cycle_relaunch_used"] = True
        record["verdict"] = "failed_first_relaunching"
        append_history(cfg.get("history_file"), record)
        save_state(cfg.get("state_file"), state)
        run_command(cfg["backup_command"], timeout=cfg.get("backup_timeout_s", 3600))
        return verify_cycle_after_relaunch(cfg, cycle_id, state, now)

    record["verdict"] = "failed_second"
    state["cycle_status"] = "failed_second"
    append_history(cfg.get("history_file"), record)
    if not state["second_failure_reported"]:
        msg = ("backup cycle %s failed verification: %s "
               "(last verified count: %s)"
               % (cycle_id, detail, state.get("last_verified_count")))
        fired = fire_alert(cfg, msg)
        record["alert_fired"] = fired
        state["second_failure_reported"] = True
        save_state(cfg.get("state_file"), state)
        return "failed_second", detail
    save_state(cfg.get("state_file"), state)
    return "failed_second", detail


def verify_cycle_after_relaunch(cfg, cycle_id, state, now):
    try:
        count = destination_count(cfg)
        good, detail = cycle_is_good(cfg, count, state)
    except Exception as exc:
        count, good, detail = None, False, "count check failed: %s" % exc
    record = {"ts": now, "cycle": cycle_id, "count": count,
              "detail": detail, "after_relaunch": True}
    if good:
        state.update({"last_verified_count": count, "last_verified_at": now,
                      "cycle_status": "recovered"})
        record["verdict"] = "recovered"
        append_history(cfg.get("history_file"), record)
        save_state(cfg.get("state_file"), state)
        return "recovered", detail
    record["verdict"] = "failed_second"
    state["cycle_status"] = "failed_second"
    msg = ("backup cycle %s failed verification twice (original + relaunch): %s "
           "(last verified count: %s)"
           % (cycle_id, detail, state.get("last_verified_count")))
    fired = []
    if not state["second_failure_reported"]:
        fired = fire_alert(cfg, msg)
        state["second_failure_reported"] = True
    record["alert_fired"] = fired
    append_history(cfg.get("history_file"), record)
    save_state(cfg.get("state_file"), state)
    return "failed_second", detail


# ---------------------------------------------------------------- demo

def demo():
    """End-to-end self-test with a fake destination (a local directory).

    The 'destination' is a folder of files; the list command counts them;
    the 'backup command' copies one more file in. Exercises: snapshot,
    good cycle, silent failure, relaunch recovery, double failure + alert.
    """
    tmp = tempfile.mkdtemp(prefix="bcv-demo-")
    dest = os.path.join(tmp, "dest")
    os.makedirs(dest)
    for i in range(3):
        open(os.path.join(dest, "obj-%d" % i), "w").close()
    alert_file = os.path.join(tmp, "alerts.log")
    counter = os.path.join(tmp, "src-counter.txt")
    with open(counter, "w") as f:
        f.write("3")

    list_cmd = ["python3", "-c",
                "import os,sys; print(len(os.listdir(os.environ['BCV_DEST'])))"]
    backup_cmd = ["python3", "-c",
                  "import os; d=os.environ['BCV_DEST']; "
                  "n=len(os.listdir(d)); open(os.path.join(d,'obj-%d'%n),'w').close()"]
    os.environ["BCV_DEST"] = dest
    cfg = {
        "list_command": list_cmd,
        "backup_command": backup_cmd,
        "state_file": os.path.join(tmp, "state.json"),
        "history_file": os.path.join(tmp, "history.jsonl"),
        "alert_command": ["python3", "-c",
                          "import os; open(os.environ['BCV_ALERT'],'a')"
                          ".write(os.environ['BACKUP_ALERT_MESSAGE']+'\\n')"],
    }
    os.environ["BCV_ALERT"] = alert_file

    results = []
    # baseline snapshot at 3
    state = load_state(cfg["state_file"])
    state["last_verified_count"] = destination_count(cfg)
    save_state(cfg["state_file"], state)
    results.append(("baseline snapshot = 3", state["last_verified_count"] == 3))
    # good cycle: one more object appears (a real backup ran)
    run_command(backup_cmd)
    status, _ = verify_cycle(cfg, "demo-cycle-1")
    results.append(("growth cycle is good", status == "good"))
    # failed cycle with no growth, relaunch adds the object -> recovered, silent
    status, _ = verify_cycle(cfg, "demo-cycle-2")
    results.append(("no-growth cycle recovered by relaunch", status == "recovered"))
    results.append(("no alert yet", not os.path.exists(alert_file)))
    # double failure: break the backup command so the relaunch adds nothing
    cfg["backup_command"] = ["python3", "-c", "pass"]
    status, _ = verify_cycle(cfg, "demo-cycle-3")
    results.append(("double failure reported", status == "failed_second"))
    results.append(("alert fired once", os.path.exists(alert_file)
                    and len(open(alert_file).read().strip().splitlines()) == 1))
    ok = all(v for _, v in results)
    for name, passed in results:
        print("%s %s" % ("PASS" if passed else "FAIL", name))
    print("demo:", "OK" if ok else "FAILED")
    return 0 if ok else 1


# ---------------------------------------------------------------- cli

def load_config(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=("snapshot", "verify", "demo"))
    ap.add_argument("--config", help="JSON config file")
    ap.add_argument("--cycle", help="cycle id (default: today's date)")
    ap.add_argument("--list-command", help="shell-free argv as JSON string")
    ap.add_argument("--state-file")
    ap.add_argument("--history-file")
    args = ap.parse_args(argv)

    if args.command == "demo":
        return demo()

    cfg = load_config(args.config) if args.config else {}
    if args.list_command:
        cfg["list_command"] = json.loads(args.list_command)
    if args.state_file:
        cfg["state_file"] = args.state_file
    if args.history_file:
        cfg["history_file"] = args.history_file
    if not cfg.get("list_command"):
        print("error: list_command is required (config file or --list-command); "
              "there is no default backup target", file=sys.stderr)
        return 2

    cycle = args.cycle or time.strftime("%Y-%m-%d")
    if args.command == "snapshot":
        try:
            count = destination_count(cfg)
        except Exception as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 2
        state = load_state(cfg.get("state_file"))
        state["last_verified_count"] = count
        state["last_verified_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        save_state(cfg.get("state_file"), state)
        print("baseline recorded: %d objects" % count)
        return 0

    status, detail = verify_cycle(cfg, cycle)
    print("cycle %s: %s — %s" % (cycle, status, detail))
    return 0 if status in ("good", "recovered") else 1


if __name__ == "__main__":
    sys.exit(main())
