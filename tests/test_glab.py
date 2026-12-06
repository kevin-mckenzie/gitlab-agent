import subprocess
import unittest

from agent.glab import Glab, GlabError, parse_json_stream
from agent.rules import MARKER

CFG = {"gitlab_url": "https://gitlab.example/", "project_id": 42, "glab_bin": "glab-fake"}


class FakeRun:
    """Stands in for subprocess.run: returns queued (returncode, stdout, stderr)."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        rc, out, err = self.results.pop(0)
        return subprocess.CompletedProcess(cmd, rc, out, err)


def make(*results):
    run = FakeRun(*results)
    sleeps = []
    return Glab(CFG, run=run, sleep=sleeps.append), run, sleeps


class ParseTest(unittest.TestCase):
    def test_single_and_concatenated_pages(self):
        self.assertEqual(parse_json_stream('{"a": 1}\n'), {"a": 1})
        self.assertEqual(parse_json_stream('[1, 2][3]\n[4]'), [1, 2, 3, 4])
        self.assertIsNone(parse_json_stream("  \n"))


class ApiTest(unittest.TestCase):
    def test_env_and_command(self):
        gl, run, _ = make((0, '{"username": "alice"}', ""))
        self.assertEqual(gl.current_user()["username"], "alice")
        cmd, kw = run.calls[0]
        self.assertEqual(cmd[:3], ["glab-fake", "api", "user"])
        self.assertEqual(kw["env"]["GITLAB_HOST"], "https://gitlab.example")

    def test_retries_429_then_succeeds(self):
        gl, run, sleeps = make((1, "", "glab: HTTP 429"), (1, "", "glab: HTTP 502"), (0, "[]", ""))
        self.assertEqual(gl.list_items("issue", "agent::request"), [])
        self.assertEqual(len(run.calls), 3)
        self.assertEqual(sleeps, [2, 4])
        self.assertIn("labels=agent%3A%3Arequest", run.calls[0][0][2])
        self.assertIn("--paginate", run.calls[0][0])

    def test_no_retry_on_404(self):
        gl, run, sleeps = make((1, '{"error":"404 Not Found"}', "glab: HTTP 404"))
        with self.assertRaises(GlabError) as ctx:
            gl.get_item("issue", 3)
        self.assertEqual(ctx.exception.status, 404)
        self.assertEqual(len(run.calls), 1)
        self.assertEqual(sleeps, [])

    def test_gives_up_after_retries(self):
        gl, run, _ = make(*[(1, "", "glab: HTTP 503")] * 5)
        with self.assertRaises(GlabError):
            gl.current_user()
        self.assertEqual(len(run.calls), 5)

    def test_set_label_removes_other_agent_labels(self):
        gl, run, _ = make((0, "{}", ""))
        gl.set_label("mr", 5, "in-review")
        cmd = run.calls[0][0]
        self.assertEqual(cmd[2], "projects/42/merge_requests/5")
        self.assertIn("add_labels=agent::in-review", cmd)
        removed = [a for a in cmd if a.startswith("remove_labels=")][0]
        self.assertIn("agent::revising", removed)
        self.assertNotIn("agent::in-review", removed)

    def test_comment_adds_marker_once(self):
        gl, run, _ = make((0, "{}", ""), (0, "{}", ""))
        gl.comment("issue", 1, "hello")
        gl.comment("issue", 1, "already\n" + MARKER)
        bodies = [[a for a in c[0] if a.startswith("body=")][0] for c in run.calls]
        self.assertTrue(bodies[0].startswith("body=AGENT COMMENT\n\nhello"))
        self.assertTrue(bodies[0].endswith(MARKER))
        self.assertEqual(bodies[1].count(MARKER), 1)
        self.assertEqual(bodies[1].count("AGENT COMMENT"), 1)

    def test_notes_drop_system(self):
        gl, _, _ = make((0, '[{"id":1,"system":true},{"id":2,"system":false}]', ""))
        self.assertEqual([n["id"] for n in gl.notes("issue", 1)], [2])

    def test_create_label_ignores_conflict(self):
        gl, _, _ = make((1, "", "glab: HTTP 409"))
        self.assertIsNone(gl.create_label("agent::request", "#fff", "x"))


if __name__ == "__main__":
    unittest.main()
