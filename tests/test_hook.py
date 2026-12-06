"""The Stop hook that keeps a job going until outcome.json exists. Runs the real script."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent / "claude-home" / "hooks" / "require-outcome.py"


class HookTest(unittest.TestCase):
    def setUp(self):
        self.job = Path(tempfile.mkdtemp())
        self.write_job("plan")

    def write_job(self, kind, cap=3):
        (self.job / "job.json").write_text(json.dumps({"kind": kind, "iid": 2, "max_stop_nudges": cap}))

    def run_hook(self, job_dir=True):
        env = {k: v for k, v in os.environ.items() if k != "AGENT_JOB_DIR"}
        if job_dir:
            env["AGENT_JOB_DIR"] = str(self.job)
        p = subprocess.run([sys.executable, str(HOOK)], input='{"hook_event_name": "Stop"}',
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout) if p.stdout.strip() else None

    def nudges(self):
        path = self.job / "stop_nudges"
        return int(path.read_text()) if path.exists() else 0

    def test_missing_outcome_blocks(self):
        out = self.run_hook()
        self.assertEqual(out["decision"], "block")
        self.assertIn("does not exist", out["reason"])
        self.assertIn("not the end of the job", out["reason"])
        self.assertEqual(self.nudges(), 1)

    def test_valid_outcome_lets_it_stop(self):
        (self.job / "outcome.json").write_text('{"status": "ok", "summary": "done"}')
        self.assertIsNone(self.run_hook())
        self.assertEqual(self.nudges(), 0)

    def test_implement_ok_needs_mr(self):
        self.write_job("implement")
        (self.job / "outcome.json").write_text('{"status": "ok", "summary": "done"}')
        out = self.run_hook()
        self.assertIn("no mr_iid", out["reason"])
        self.assertIn("open the MR", out["reason"])

    def test_split_needs_issues(self):
        self.write_job("implement")
        (self.job / "outcome.json").write_text('{"status": "split", "summary": "s", "issues": [11, 12]}')
        self.assertIsNone(self.run_hook())
        (self.job / "outcome.json").write_text('{"status": "split", "summary": "s"}')
        out = self.run_hook()
        self.assertIn("no issues list", out["reason"])
        self.assertIn("split-issue", out["reason"])

    def test_invalid_json_names_the_error(self):
        (self.job / "outcome.json").write_text("{nope")
        self.assertIn("not valid JSON", self.run_hook()["reason"])

    def test_bad_status(self):
        (self.job / "outcome.json").write_text('{"status": "done"}')
        self.assertIn("'done'", self.run_hook()["reason"])

    def test_gives_up_after_cap(self):
        for _ in range(3):
            self.assertIsNotNone(self.run_hook())
        self.assertIsNone(self.run_hook())
        self.assertEqual(self.nudges(), 3)

    def test_outside_a_job_does_nothing(self):
        self.assertIsNone(self.run_hook(job_dir=False))


if __name__ == "__main__":
    unittest.main()
