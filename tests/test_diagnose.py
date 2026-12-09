import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from agent import diagnose
from tests import test_poller as tp

FIX = Path(__file__).parent / "fixtures"


class TranscriptTest(unittest.TestCase):
    def test_last_steps_of_the_issue_2_session(self):
        with open(FIX / "transcript_stopped_early.jsonl") as f:
            steps = diagnose.last_steps(f)
        self.assertEqual(len(steps), 8)
        self.assertEqual(steps[-3:], ["Skill simplify", "Skill code-review", "Skill security-review"])
        self.assertTrue(all(len(s) <= 110 for s in steps))

    def test_find_transcript(self):
        home = Path(tempfile.mkdtemp())
        (home / "projects" / "-x-repo").mkdir(parents=True)
        path = home / "projects" / "-x-repo" / "abc.jsonl"
        path.write_text("")
        self.assertEqual(diagnose.find_transcript(str(home), "abc"), path)
        self.assertIsNone(diagnose.find_transcript(str(home), "nope"))
        self.assertIsNone(diagnose.find_transcript(str(home), None))

    def test_find_transcript_without_session_id(self):
        """A job killed on timeout has no session id: fall back to the job's project folder."""
        home = Path(tempfile.mkdtemp())
        folder = home / "projects" / "-w-jobs-20261206-143757-issue-4-repo"
        folder.mkdir(parents=True)
        (folder / "s1.jsonl").write_text("")
        found = diagnose.find_transcript(str(home), None, "/w/jobs/20261206-143757-issue-4")
        self.assertEqual(found, folder / "s1.jsonl")
        self.assertIsNone(diagnose.find_transcript(str(home), None, "/w/jobs/other-job"))


class OutcomeTest(unittest.TestCase):
    def test_read_outcome(self):
        d = Path(tempfile.mkdtemp())
        self.assertEqual(diagnose.read_outcome(d), (None, None))
        (d / "outcome.json").write_text("{bad")
        self.assertIn("not valid JSON", diagnose.read_outcome(d)[1])
        for status in ("ok", "waiting", "no_reply"):
            (d / "outcome.json").write_text('{"status": "%s"}' % status)
            self.assertEqual(diagnose.read_outcome(d), ({"status": status}, None))
        (d / "outcome.json").write_text('{"status": "needs_info"}')
        self.assertIn("status is", diagnose.read_outcome(d)[1])
        (d / "outcome.json").write_text('{"status": "split", "issues": [11, 12]}')
        self.assertEqual(diagnose.read_outcome(d)[0]["issues"], [11, 12])
        for bad in ('{"status": "split"}', '{"status": "split", "issues": []}',
                    '{"status": "split", "issues": ["#11"]}'):
            (d / "outcome.json").write_text(bad)
            self.assertIn("issues", diagnose.read_outcome(d)[1])


class UnpushedTest(tp.JobTestBase):
    def test_detects_local_commits(self):
        clone = self.tmp / "clone"
        tp.git("clone", str(self.tmp / "remote" / "g" / "p.git"), str(clone))
        self.assertIsNone(diagnose.unpushed_work(clone, "main"))
        tp.git("checkout", "-b", "agent/2-x", cwd=clone)
        (clone / "a.txt").write_text("a")
        tp.git("add", ".", cwd=clone)
        tp.git("commit", "-m", "Validate names", cwd=clone)
        up = diagnose.unpushed_work(clone, "main")
        self.assertEqual(up["branch"], "agent/2-x")
        self.assertEqual(len(up["commits"]), 1)
        self.assertIn("Validate names", up["commits"][0])
        self.assertFalse(up["branch_on_origin"])
        self.assertFalse(up["dirty"])

    def test_collect_reads_job_dir(self):
        job = self.tmp / "job"
        job.mkdir()
        (job / "stop_nudges").write_text("3")
        (job / "job.json").write_text(json.dumps({"max_turns": 200, "timeout_minutes": 120}))
        result = {"result": "done", "num_turns": 28, "total_cost_usd": 0.32, "session_id": None,
                  "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "python -m pytest -q"}}]}
        facts = diagnose.collect(self.cfg, job, "stopped_early", result=result, duration_s=77)
        self.assertEqual(facts["nudges"], 3)
        self.assertEqual(facts["max_turns"], 200)
        self.assertEqual(facts["denied"], ["Bash python -m pytest -q"])
        self.assertIsNone(facts["unpushed"])


def facts(**kw):
    base = {"reason": "stopped_early", "detail": "", "nudges": 3, "steps": [], "last_message": "",
            "denied": [], "unpushed": None, "job_dir": "/w/jobs/j", "num_turns": 28, "cost_usd": 0.32,
            "duration_s": 77, "max_turns": 200, "timeout_minutes": 120, "tries": 5}
    base.update(kw)
    return base


class FormatTest(unittest.TestCase):
    def test_every_reason_formats(self):
        for reason in diagnose.REASONS:
            text = diagnose.format_comment(facts(reason=reason, detail="boom"), "claude-bot")
            self.assertNotIn("{", text.split("\n")[0], reason)
            self.assertIn("**To retry:**", text)

    def test_full_comment(self):
        text = diagnose.format_comment(facts(
            steps=["Skill code-review", "Skill security-review"],
            last_message="# Security review: no vulnerabilities found",
            denied=["Bash python -m pytest -q"],
            unpushed={"branch": "agent/2-x", "commits": ["b3d9737 Validate names"], "dirty": True,
                      "branch_on_origin": False}), "claude-bot")
        self.assertIn("This request didn't finish: the agent ended its session", text)
        self.assertIn("3 reminder(s)", text)
        self.assertIn("2. `Skill security-review`", text)
        self.assertIn("1 commit(s) on `agent/2-x` were not pushed and uncommitted changes", text)
        self.assertIn("`/w/jobs/j/repo`", text)
        self.assertIn("`Bash python -m pytest -q`", text)
        self.assertIn("<details><summary>The agent's last message</summary>", text)
        self.assertIn("Mention @claude-bot again in this thread to retry", text)
        self.assertIn("Job: 28 turns, $0.32, 1m17s.", text)

    def test_retry_hint(self):
        self.assertIn("@claude-bot", diagnose.retry_hint("claude-bot"))
        self.assertIn("Mention me again", diagnose.retry_hint())

    def test_long_message_truncated_and_backticks_safe(self):
        text = diagnose.format_comment(facts(last_message="x" * 5000, steps=["Bash echo `hi`"]))
        self.assertIn("(truncated)", text)
        self.assertIn("`Bash echo 'hi'`", text)


if __name__ == "__main__":
    unittest.main()
