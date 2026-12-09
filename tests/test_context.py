"""request.md rendering."""
import unittest

from agent import context, rules

BOT = "claude-bot"


def unit(kind="mr", triggers=None, notes=None, mode="write", **item_kw):
    raw = {"iid": 4, "title": "Add DELETE", "state": "opened", "author": {"username": "alice"},
           "created_at": "2026-12-01T10:00:00Z", "description": "Adds the endpoint.",
           "web_url": "https://gl/g/p/-/merge_requests/4", "assignees": [], "reviewers": [{"username": BOT}],
           "source_branch": "feature", "target_branch": "main", "project_id": 1, "source_project_id": 1,
           "diff_refs": {"base_sha": "b", "start_sha": "s", "head_sha": "h"},
           "head_pipeline": {"status": "failed"}}
    raw.update(item_kw)
    item = rules.normalize_item(kind, raw)
    return {"target": (kind, 4), "item": item, "notes": notes or [], "triggers": triggers or [],
            "mode": mode, "todo_ids": []}


def note(nid, author, body, did="d1", **kw):
    n = {"id": nid, "discussion_id": did, "individual": False, "author": author, "author_id": 1,
         "created_at": "2026-12-02T09:00:00Z", "body": body, "type": None, "position": None,
         "resolvable": False, "resolved": False}
    n.update(kw)
    return n


class RenderTest(unittest.TestCase):
    def test_diff_thread_mention(self):
        pos = {"new_path": "api/routes.py", "new_line": 42, "head_sha": "h", "base_sha": "b", "start_sha": "s"}
        n = note(10, "alice", "@claude-bot is this safe?", type="DiffNote", position=pos, resolvable=True)
        t = rules.trigger("mention", ("mr", 4), n["created_at"], author="alice", note=n)
        text = context.render_request(unit(triggers=[t], notes=[n, note(11, BOT, "earlier answer")]),
                                      BOT, "/w/jobs/j")
        self.assertIn("# Request for @claude-bot on MR !4: Add DELETE", text)
        self.assertIn("Branches: `feature` → `main`", text)
        self.assertIn("Pipeline: failed", text)
        self.assertIn("head_sha `h`", text)
        self.assertIn("### 1. @alice mentioned you", text)
        self.assertIn("on the diff at `api/routes.py` line 42", text)
        self.assertIn("> @claude-bot is this safe?", text)
        self.assertIn("`git show h:api/routes.py`", text)
        self.assertIn("glab api -X POST projects/:id/merge_requests/4/discussions/d1/notes "
                      "-F body=@/w/jobs/j/reply-1.md", text)
        self.assertIn("**Thread `d1`** on `api/routes.py` line 42 (unresolved)", text)
        self.assertIn("note 10 ★ request", text)
        self.assertIn("- you, ", text)  # the agent's own note
        self.assertIn("full: you may change code", text)

    def test_issue_assignment_without_thread(self):
        t = rules.trigger("assigned", ("issue", 4), "2026-12-02T09:00:00Z", author="bob", todo_id=1)
        text = context.render_request(unit("issue", triggers=[t], mode="read"), BOT, "/j")
        self.assertIn("@bob assigned this issue to you", text)
        self.assertIn("**read-only**", text)
        self.assertIn("with a new comment (start it with @bob)", text)
        self.assertIn("projects/:id/issues/4/notes -F body=@/j/reply-1.md", text)
        self.assertIn("(no comments)", text)
        self.assertNotIn("Pipeline", text)

    def test_fork_and_truncation(self):
        notes = [note(i, "alice", "x" * 5000 if i == 1 else "n%d" % i) for i in range(1, 70)]
        text = context.render_request(unit(source_project_id=9, notes=notes), BOT, "/j")
        self.assertIn("comes from a fork", text)
        self.assertIn("older comments omitted", text)
        self.assertNotIn("n5\n", text)
        self.assertIn("n69", text)


if __name__ == "__main__":
    unittest.main()
