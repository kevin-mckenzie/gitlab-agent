"""Pure rules: To-Do items, conversation triggers, grouping, scheduling, replies."""
import unittest

from agent import rules
from agent.rules import MARKER

BOT = "claude-bot"
DEVS = {"alice", "bob"}


def is_director(username, user_id=None):
    return username in DEVS


def raw_item(kind="issue", iid=1, author="alice", assignees=(), reviewers=(), state="opened",
             created="2026-12-01T10:00:00Z", description="desc"):
    return {"iid": iid, "title": "T%d" % iid, "state": state, "author": {"username": author},
            "created_at": created, "description": description,
            "assignees": [{"username": a} for a in assignees],
            "reviewers": [{"username": r} for r in reviewers],
            "source_branch": "feature" if kind == "mr" else None}


def item(kind="issue", **kw):
    return rules.normalize_item(kind, raw_item(kind, **kw))


def discussion(did, *notes, individual=False):
    return {"id": did, "individual_note": individual, "notes": list(notes)}


def rnote(nid, author, at, body, **kw):
    n = {"id": nid, "author": {"username": author, "id": hash(author) % 1000}, "created_at": at,
         "body": body, "system": False}
    n.update(kw)
    return n


def todo(tid, action, kind="Issue", iid=1, author="alice", note_id=None, at="2026-12-02T10:00:00Z",
         body=""):
    url = "https://gl/g/p/-/issues/%d" % iid + ("#note_%d" % note_id if note_id else "")
    return rules.normalize_todo({"id": tid, "action_name": action, "target_type": kind,
                                 "target": {"iid": iid}, "target_url": url,
                                 "author": {"username": author, "id": 7}, "body": body,
                                 "created_at": at})


SINCE = "2026-12-02T00:00:00Z"


class MentionTest(unittest.TestCase):
    def test_mentions(self):
        self.assertTrue(rules.mentions("@claude-bot can you look?", BOT))
        self.assertTrue(rules.mentions("thanks @Claude-Bot.", BOT))
        self.assertTrue(rules.mentions("(cc @claude-bot)", BOT))
        self.assertFalse(rules.mentions("@claude-bot2 hi", BOT))
        self.assertFalse(rules.mentions("@claude-bot.x hi", BOT))
        self.assertFalse(rules.mentions("mail me at x@claude-bot", BOT))
        self.assertFalse(rules.mentions("claude-bot", BOT))
        self.assertFalse(rules.mentions("", BOT))

    def test_agent_text_adds_marker_once(self):
        self.assertTrue(rules.agent_text("hi").endswith(MARKER))
        self.assertEqual(rules.agent_text("hi\n" + MARKER).count(MARKER), 1)


class TodoTest(unittest.TestCase):
    def test_target_keys(self):
        self.assertEqual(rules.parse_target_key(rules.target_key(("mr", 12))), ("mr", 12))

    def test_is_fork(self):
        raw = raw_item("mr")
        self.assertFalse(rules.normalize_item("mr", dict(raw, project_id=1, source_project_id=1))["is_fork"])
        self.assertTrue(rules.normalize_item("mr", dict(raw, project_id=1, source_project_id=2))["is_fork"])
        self.assertFalse(rules.normalize_item("mr", raw)["is_fork"])

    def test_normalize_parses_note_anchor(self):
        t = todo(5, "mentioned", note_id=123)
        self.assertEqual((t["kind"], t["iid"], t["note_id"], t["author"]), ("issue", 1, 123, "alice"))
        self.assertIsNone(todo(6, "mentioned")["note_id"])

    def test_types(self):
        self.assertEqual(rules.todo_type(todo(1, "directly_addressed")), "mention")
        self.assertEqual(rules.todo_type(todo(1, "assigned")), "assigned")
        self.assertEqual(rules.todo_type(todo(1, "assigned", kind="MergeRequest")), "mr_assigned")
        self.assertEqual(rules.todo_type(todo(1, "review_requested", kind="MergeRequest")), "review_requested")
        self.assertIsNone(rules.todo_type(todo(1, "review_requested")))  # not on an issue
        self.assertIsNone(rules.todo_type(todo(1, "marked")))
        self.assertIsNone(rules.todo_type(todo(1, "mentioned", kind="Commit")))

    def test_mention_resolves_thread_and_body(self):
        it = item()
        notes = rules.normalize_discussions([discussion("d1", rnote(123, "alice", "2026-12-02T09:00:00Z",
                                                                    "@claude-bot why?"))])
        trig, refused, ignored = rules.todo_triggers([todo(5, "mentioned", note_id=123)], it, notes, BOT,
                                                     is_director)
        self.assertEqual((len(trig), refused, ignored), (1, [], []))
        t = trig[0]
        self.assertEqual((t["type"], t["discussion_id"], t["body"], t["todo_ids"]),
                         ("mention", "d1", "@claude-bot why?", [5]))

    def test_description_mention_uses_description(self):
        it = item(description="@claude-bot please do X")
        trig, _, _ = rules.todo_triggers([todo(5, "mentioned")], it, [], BOT, is_director)
        self.assertEqual(trig[0]["body"], "@claude-bot please do X")
        self.assertIsNone(trig[0]["discussion_id"])

    def test_non_director_is_refused_and_agent_and_ignored_users_skipped(self):
        it = item()
        todos = [todo(1, "mentioned", author="guest"), todo(2, "mentioned", author=BOT),
                 todo(3, "mentioned", author="renovate"), todo(4, "marked")]
        trig, refused, ignored = rules.todo_triggers(todos, it, [], BOT, is_director, ["renovate"])
        self.assertEqual(trig, [])
        self.assertEqual([t["author"] for t in refused], ["guest"])
        self.assertEqual(sorted(ignored), [2, 3, 4])

    def test_pipeline_events_only_on_the_agents_mr(self):
        todos = [todo(1, "build_failed", kind="MergeRequest", author="ci-user")]
        for it in (item("mr", author=BOT), item("mr", assignees=[BOT])):
            self.assertEqual(len(rules.todo_triggers(todos, it, [], BOT, is_director)[0]), 1)
        for it in (item("mr", author="alice"), item("mr", reviewers=[BOT])):  # reviewing isn't owning
            self.assertEqual(rules.todo_triggers(todos, it, [], BOT, is_director)[2], [1])

    def test_missing_note_keeps_its_id(self):
        it = item(description="@claude-bot in the description")
        trig, _, _ = rules.todo_triggers([todo(5, "mentioned", note_id=99, body="note text")], it, [],
                                         BOT, is_director)
        self.assertEqual((trig[0]["note_id"], trig[0]["source"], trig[0]["body"]),
                         (99, ("note", 99), "note text"))
        scan = rules.scan_triggers(dict(it, created_at="2026-12-02T09:00:00Z"), [], BOT, SINCE, is_director)
        self.assertEqual(len(rules.merge_triggers(trig, scan)), 2)

    def test_mention_already_handled_by_scan_is_ignored(self):
        it = item()
        notes = rules.normalize_discussions([discussion("d1", rnote(123, "alice", "2026-12-02T09:00:00Z",
                                                                    "@claude-bot why?"))])
        todos = [todo(5, "mentioned", note_id=123)]
        trig, _, ignored = rules.todo_triggers(todos, it, notes, BOT, is_director,
                                               handled="2026-12-02T09:00:00Z")
        self.assertEqual((trig, ignored), ([], [5]))
        trig, _, _ = rules.todo_triggers(todos, it, notes, BOT, is_director, handled="2026-12-02T08:00:00Z")
        self.assertEqual(len(trig), 1)


class ScanTest(unittest.TestCase):
    def scan(self, it, *discussions, since=SINCE):
        notes = rules.normalize_discussions(list(discussions))
        return rules.scan_triggers(it, notes, BOT, since, is_director, ["renovate"])

    def test_unwatched_item_needs_mention_or_agent_thread(self):
        trig = self.scan(item(),
                         discussion("d1", rnote(1, "alice", "2026-12-02T09:00:00Z", "unrelated")),
                         discussion("d2", rnote(2, "alice", "2026-12-02T09:01:00Z", "hey @claude-bot")),
                         discussion("d3", rnote(3, BOT, "2026-12-02T09:02:00Z", "answer"),
                                    rnote(4, "bob", "2026-12-02T09:03:00Z", "follow-up")))
        self.assertEqual([(t["type"], t["note_id"]) for t in trig], [("mention", 2), ("reply", 4)])

    def test_watched_items_count_every_director_comment(self):
        for it in (item(assignees=[BOT]), item("mr", author=BOT), item("mr", reviewers=[BOT]),
                   item("mr", assignees=[BOT])):
            trig = self.scan(it, discussion("d1", rnote(1, "alice", "2026-12-02T09:00:00Z", "go")))
            self.assertEqual([t["type"] for t in trig], ["comment"], it)

    def test_closed_watched_item_needs_mention(self):
        it = item(assignees=[BOT], state="closed")
        self.assertEqual(self.scan(it, discussion("d1", rnote(1, "alice", "2026-12-02T09:00:00Z", "x"))), [])

    def test_filters(self):
        it = item(assignees=[BOT])
        trig = self.scan(it, discussion(
            "d1",
            rnote(1, "alice", "2026-12-01T09:00:00Z", "old"),                 # before the watermark
            rnote(2, "guest", "2026-12-02T09:00:00Z", "@claude-bot pls"),     # not a director
            rnote(3, "renovate", "2026-12-02T09:00:00Z", "@claude-bot"),      # ignored user
            rnote(4, "alice", "2026-12-02T09:00:00Z", "marked\n" + MARKER),   # agent text
            rnote(5, BOT, "2026-12-02T09:00:00Z", "mine"),                    # the agent
            rnote(6, "bob", "2026-12-02T09:05:00Z", "new")))
        self.assertEqual([t["note_id"] for t in trig], [6])

    def test_new_item_description_mention(self):
        it = item(created="2026-12-02T09:00:00Z", description="@claude-bot build this")
        trig = self.scan(it)
        self.assertEqual([(t["type"], t["note_id"]) for t in trig], [("mention", None)])
        self.assertEqual(self.scan(item(description="@claude-bot old issue")), [])

    def test_diff_note_keeps_position(self):
        pos = {"new_path": "a.py", "new_line": 12, "head_sha": "h"}
        trig = self.scan(item("mr"), discussion("d1", rnote(1, "alice", "2026-12-02T09:00:00Z",
                                                            "@claude-bot is this right?",
                                                            type="DiffNote", position=pos)))
        self.assertEqual(trig[0]["position"], pos)


class GroupTest(unittest.TestCase):
    def test_merge_dedups_todo_and_scan(self):
        it = item()
        notes = rules.normalize_discussions([discussion("d1", rnote(1, "alice", "2026-12-02T09:00:00Z",
                                                                    "@claude-bot hi"))])
        scan = rules.scan_triggers(it, notes, BOT, SINCE, is_director)
        from_todo, _, _ = rules.todo_triggers([todo(9, "mentioned", note_id=1)], it, notes, BOT, is_director)
        merged = rules.merge_triggers(from_todo, scan)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["todo_ids"], [9])

    def test_job_mode(self):
        def t(kind):
            return {"type": kind}
        self.assertEqual(rules.job_mode([t("assigned")]), "read")
        self.assertEqual(rules.job_mode([t("review_requested")]), "read")
        self.assertEqual(rules.job_mode([t("assigned"), t("comment")]), "write")
        self.assertEqual(rules.job_mode([t("mr_assigned")]), "write")
        self.assertEqual(rules.job_mode([t("mention")]), "write")

    def test_make_unit_and_watermark(self):
        it = item()
        trigs = [rules.trigger("comment", ("issue", 1), "2026-12-02T09:00:00Z", author="alice", todo_id=3),
                 rules.trigger("comment", ("issue", 1), "2026-12-02T10:00:00Z", author="bob")]
        unit = rules.make_unit(it, [], trigs)
        self.assertEqual((unit["target"], unit["todo_ids"], unit["mode"]), (("issue", 1), [3], "write"))
        self.assertEqual(rules.handled_until(trigs, "2026-12-01T00:00:00Z"), "2026-12-02T10:00:00+00:00")
        self.assertEqual(rules.handled_until(trigs[:1], "2026-12-03T00:00:00Z"), "2026-12-03T00:00:00+00:00")


def unit(iid, oldest, kind="issue"):
    return {"target": (kind, iid), "oldest": rules.parse_ts(oldest)}


class PlanWorkTest(unittest.TestCase):
    NOW = "2026-12-02T12:00:00Z"

    def test_oldest_first_within_slots(self):
        units = [unit(1, "2026-12-02T10:00:00Z"), unit(2, "2026-12-02T09:00:00Z"), unit(3, "2026-12-02T11:00:00Z")]
        start, deferred = rules.plan_work(units, 2)
        self.assertEqual([u["target"][1] for u in start], [2, 1])
        self.assertEqual([u["target"][1] for u in deferred], [3])
        self.assertEqual(rules.plan_work(units, -1)[0], [])

    def test_hourly_cap(self):
        history = {("issue", 1): ["2026-12-02T11:%02d:00Z" % m for m in (10, 20, 30)] + ["2026-12-02T10:00:00Z"]}
        self.assertTrue(rules.over_hourly_cap(history, ("issue", 1), self.NOW, 3))
        self.assertFalse(rules.over_hourly_cap(history, ("issue", 1), self.NOW, 4))
        self.assertFalse(rules.over_hourly_cap(history, ("issue", 2), self.NOW, 1))
        self.assertFalse(rules.over_hourly_cap(history, ("issue", 1), self.NOW, 0))


class ReplyTest(unittest.TestCase):
    def test_reply_target(self):
        ts = [{"discussion_id": None, "author": "alice"}, {"discussion_id": "d2", "author": "bob"}]
        self.assertEqual(rules.reply_target(ts), ("d2", "bob"))
        self.assertEqual(rules.reply_target(ts[:1]), (None, "alice"))
        self.assertEqual(rules.reply_target([]), (None, None))

    def test_fallback_reply(self):
        self.assertIsNone(rules.fallback_reply({"status": "ok", "summary": "x"}, posted=True))
        self.assertIsNone(rules.fallback_reply({"status": "no_reply"}, posted=False))
        self.assertIsNone(rules.fallback_reply({"status": "failed"}, posted=False))
        self.assertEqual(rules.fallback_reply({"status": "ok", "summary": "Fixed.", "mr_iid": 4}, False),
                         "Fixed.\n\nMR: !4")
        self.assertIn("#11, #12", rules.fallback_reply({"status": "split", "issues": [11, 12]}, False))
        self.assertEqual(rules.fallback_reply({"status": "waiting"}, False), "Done.")

    def test_refusal_text(self):
        self.assertIn("@guest", rules.refusal_text("guest", "Developer"))
        self.assertIn("Developer role", rules.refusal_text("guest", "Developer"))


class TimeTest(unittest.TestCase):
    def test_parse_ts_fractions(self):
        self.assertEqual(rules.parse_ts("2026-12-05T10:00:00.1Z").microsecond, 100000)
        self.assertEqual(rules.parse_ts("2026-12-05T10:00:00.123456789+01:00").microsecond, 123456)


if __name__ == "__main__":
    unittest.main()
