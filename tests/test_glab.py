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
        self.assertEqual(gl.todos(), [])
        self.assertEqual(len(run.calls), 3)
        self.assertEqual(sleeps, [2, 4])
        path = run.calls[0][0][2]
        self.assertTrue(path.startswith("todos?"))
        self.assertIn("project_id=42", path)
        self.assertIn("state=pending", path)
        self.assertIn("--paginate", run.calls[0][0])

    def test_no_retry_on_404(self):
        gl, run, sleeps = make((1, '{"error":"404 Not Found"}', "glab: HTTP 404"))
        with self.assertRaises(GlabError) as ctx:
            gl.get_item("issue", 3)
        self.assertEqual(ctx.exception.status, 404)
        self.assertEqual((len(run.calls), sleeps), (1, []))

    def test_gives_up_after_retries(self):
        gl, run, _ = make(*[(1, "", "glab: HTTP 503")] * 5)
        with self.assertRaises(GlabError):
            gl.current_user()
        self.assertEqual(len(run.calls), 5)

    def test_comment_and_reply_add_marker_once(self):
        gl, run, _ = make((0, "{}", ""), (0, "{}", ""))
        gl.comment("issue", 1, "hello")
        gl.reply("mr", 2, "abc", "already\n" + MARKER)
        self.assertEqual(run.calls[0][0][2], "projects/42/issues/1/notes")
        self.assertEqual(run.calls[1][0][2], "projects/42/merge_requests/2/discussions/abc/notes")
        bodies = [[a for a in c[0] if a.startswith("body=")][0] for c in run.calls]
        self.assertEqual(bodies[0], "body=hello\n\n" + MARKER)
        self.assertEqual(bodies[1].count(MARKER), 1)

    def test_list_updated_and_discussions(self):
        gl, run, _ = make((0, "[]", ""), (0, "[]", ""))
        gl.list_updated("mr", "2026-12-06T12:00:00+00:00")
        gl.discussions("issue", 3)
        self.assertIn("projects/42/merge_requests?updated_after=2026-12-06T12%3A00%3A00%2B00%3A00",
                      run.calls[0][0][2])
        self.assertTrue(run.calls[1][0][2].startswith("projects/42/issues/3/discussions"))

    def test_access_level(self):
        gl, run, _ = make((0, '{"access_level": 40}', ""), (1, "", "glab: HTTP 404"))
        self.assertEqual(gl.access_level(7), 40)
        self.assertEqual(run.calls[0][0][2], "projects/42/members/all/7")
        self.assertEqual(gl.access_level(8), 0)

    def test_award_emoji_ignores_already_awarded(self):
        gl, run, _ = make((0, "{}", ""), (1, "", "glab: HTTP 404"))
        gl.award_emoji("mr", 2, 55)
        self.assertEqual(run.calls[0][0][2], "projects/42/merge_requests/2/notes/55/award_emoji")
        self.assertIn("name=eyes", run.calls[0][0])
        self.assertIsNone(gl.award_emoji("issue", 1))

    def test_mark_todo_done(self):
        gl, run, _ = make((0, "{}", ""))
        gl.mark_todo_done(9)
        self.assertEqual(run.calls[0][0][2:5], ["todos/9/mark_as_done", "-X", "POST"])


if __name__ == "__main__":
    unittest.main()
