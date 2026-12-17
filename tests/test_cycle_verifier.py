#!/usr/bin/env python3
"""Self-tests for cycle_verifier.py (stdlib unittest, temp dirs only)."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CLI = os.path.join(ROOT, "cycle_verifier.py")

spec = importlib.util.spec_from_file_location("cycle_verifier", CLI)
cv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cv)

COUNT_CMD = ["python3", "-c",
             "import os,sys; print(len(os.listdir(os.environ['BCV_TEST_DEST'])))"]
ADD_CMD = ["python3", "-c",
           "import os; d=os.environ['BCV_TEST_DEST']; n=len(os.listdir(d)); "
           "open(os.path.join(d, 'obj-%d' % n), 'w').close()"]
NOOP_CMD = ["python3", "-c", "pass"]


class VerifierCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bcv-test-")
        self.dest = os.path.join(self.tmp, "dest")
        os.makedirs(self.dest)
        os.environ["BCV_TEST_DEST"] = self.dest
        self.alert_file = os.path.join(self.tmp, "alerts.log")
        os.environ["BCV_TEST_ALERT"] = self.alert_file
        self.cfg = {
            "list_command": COUNT_CMD,
            "backup_command": ADD_CMD,
            "state_file": os.path.join(self.tmp, "state.json"),
            "history_file": os.path.join(self.tmp, "history.jsonl"),
            "alert_command": ["python3", "-c",
                              "import os; open(os.environ['BCV_TEST_ALERT'], 'a')"
                              ".write(os.environ['BACKUP_ALERT_MESSAGE'] + '\\n')"],
        }
        for i in range(2):
            self.add_object()

    def add_object(self):
        n = len(os.listdir(self.dest))
        open(os.path.join(self.dest, "obj-%d" % n), "w").close()

    def snapshot(self, count=None):
        state = cv.load_state(self.cfg["state_file"])
        state["last_verified_count"] = (
            cv.destination_count(self.cfg) if count is None else count)
        cv.save_state(self.cfg["state_file"], state)

    def alerts(self):
        if not os.path.exists(self.alert_file):
            return []
        return open(self.alert_file).read().strip().splitlines()


class TestParseCount(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(cv.parse_count("123"), 123)
        self.assertEqual(cv.parse_count('{"total_objects": 42}'), 42)
        self.assertEqual(cv.parse_count('{"objects": {"count": 7}}'), 7)
        self.assertEqual(cv.parse_count("Total objects: 12,480\nTotal size: 2 GiB"), 12480)
        with self.assertRaises(ValueError):
            cv.parse_count("no numbers here")


class TestCycles(VerifierCase):
    def test_growth_passes(self):
        self.snapshot()
        self.add_object()
        status, _ = cv.verify_cycle(self.cfg, "c1")
        self.assertEqual(status, "good")
        state = cv.load_state(self.cfg["state_file"])
        self.assertEqual(state["last_verified_count"], 3)

    def test_zero_growth_relaunches_and_recovers_silently(self):
        self.snapshot()
        status, _ = cv.verify_cycle(self.cfg, "c2")  # relaunch adds one
        self.assertEqual(status, "recovered")
        self.assertEqual(self.alerts(), [])

    def test_double_failure_alerts_once(self):
        self.snapshot()
        self.cfg["backup_command"] = NOOP_CMD
        status, _ = cv.verify_cycle(self.cfg, "c3")
        self.assertEqual(status, "failed_second")
        self.assertEqual(len(self.alerts()), 1)
        # a repeat verify in the same cycle must not alert again
        cv.verify_cycle(self.cfg, "c3")
        self.assertEqual(len(self.alerts()), 1)

    def test_manifest_match_counts_as_good(self):
        self.snapshot()
        self.cfg["expected_count"] = 2
        status, detail = cv.verify_cycle(self.cfg, "c4")
        self.assertEqual(status, "good")
        self.assertIn("manifest", detail)

    def test_missing_completion_marker_fails(self):
        self.snapshot()
        self.add_object()
        log = os.path.join(self.tmp, "backup.log")
        open(log, "w").write("started...\n")
        self.cfg["completion_log"] = log
        self.cfg["completion_marker"] = "Backup complete."
        self.cfg["backup_command"] = NOOP_CMD
        status, detail = cv.verify_cycle(self.cfg, "c5")
        self.assertEqual(status, "failed_second")
        self.assertIn("marker", detail)

    def test_history_is_jsonl(self):
        self.snapshot()
        self.add_object()
        cv.verify_cycle(self.cfg, "c6")
        rows = [json.loads(l) for l in open(self.cfg["history_file"])]
        self.assertTrue(any(r["verdict"] == "good" for r in rows))


class TestCli(unittest.TestCase):
    def test_demo_mode(self):
        r = subprocess.run([sys.executable, CLI, "demo"],
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("demo: OK", r.stdout)

    def test_verify_requires_list_command(self):
        r = subprocess.run([sys.executable, CLI, "verify"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
