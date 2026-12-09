"""Job runner, scheduler and finalize tests with a fake claude and an in-memory GitLab.
No model, no network."""
import ast
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent import poller, rules
from agent.rules import MARKER

ROOT = Path(__file__).resolve().parent.parent
FAKE_CLAUDE = str(ROOT / "tests" / "fixtures" / "fake_claude.py")
BOT = "claude-bot"


def git(*args, cwd=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def make_unit(kind="issue", iid=7, mode="write", title="Add DELETE", source_branch=None,
              triggers=None, notes=None, **raw_kw):
    raw = {"iid": iid, "title": title, "author": {"username": "alice"},
           "created_at": "2026-12-01T00:00:00Z", "source_branch": source_branch,
           "target_branch": "main" if kind == "mr" else None}
    raw.update(raw_kw)
    item = rules.normalize_item(kind, raw)
    triggers = triggers or [rules.trigger("mention", (kind, iid), "2026-12-02T09:00:00Z", author="alice",
                                          body="@claude-bot please")]
    unit = rules.make_unit(item, notes or [], triggers)
    unit["mode"] = mode
    return unit


class JobTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        remote = self.tmp / "remote" / "g" / "p.git"
        git("init", "--bare", "-b", "main", str(remote))
        seed = self.tmp / "seed"
        git("init", "-b", "main", str(seed))
        (seed / "README").write_text("hi\n")
        git("add", ".", cwd=seed)
        git("commit", "-m", "init", cwd=seed)
        git("push", str(remote), "main", cwd=seed)
        self.cfg = poller.load_config(self._write_cfg({
            "gitlab_url": "file://" + str(self.tmp / "remote"),
            "project_id": 1, "project_path": "g/p", "default_branch": "main",
            "work_dir": str(self.tmp / "work"),
            "test_command": "make test", "allowed_test_commands": ["pytest *"],
            "scoped_test_hint": "pytest tests/test_x.py",
            "claude_bin": FAKE_CLAUDE, "rate_limit_cooldown_seconds": 0,
            "claude_config_dir": str(self.tmp / "claude-home"),
        }))
        self.cfg["_user"] = BOT

    def _write_cfg(self, data):
        p = self.tmp / "cfg.json"
        p.write_text(json.dumps(data))
        return str(p)

    def push_branch(self, name):
        seed = self.tmp / "seed"
        git("checkout", "-b", name, cwd=seed)
        git("push", str(self.tmp / "remote" / "g" / "p.git"), name, cwd=seed)

    def run_job(self, fake_mode, unit=None, extra_env=None):
        unit = unit or make_unit()
        env = {**os.environ, "FAKE_MODE": fake_mode, "GITLAB_TOKEN": "x"}
        env.pop(poller.REVIEWER_MODEL_ENV, None)
        env.update(extra_env or {})
        sleeps = []
        job_dir, outcome, self.facts = poller.run_job(self.cfg, unit, base_env=env, sleep=sleeps.append)
        calls = [json.loads(line) for line in (job_dir / "calls.jsonl").read_text().splitlines()] \
            if (job_dir / "calls.jsonl").exists() else []
        return job_dir, outcome, calls, sleeps


def arg(argv, flag):
    return argv[argv.index(flag) + 1]


class RunJobTest(JobTestBase):
    def test_ok(self):
        job_dir, outcome, calls, _ = self.run_job("ok")
        self.assertEqual(outcome["status"], "ok")
        self.assertIsNone(self.facts)
        self.assertTrue(job_dir.name.endswith("-issue-7"))
        job = json.loads((job_dir / "job.json").read_text())
        self.assertEqual((job["kind"], job["iid"], job["mode"], job["max_stop_nudges"]), ("issue", 7, "write", 3))
        self.assertTrue((job_dir / "repo" / "README").exists())
        self.assertEqual(calls[0]["cwd"], str(job_dir / "repo"))
        prompt = (job_dir / "prompt.md").read_text()
        self.assertIn("request on issue #7", prompt)
        self.assertIn(str(job_dir / "request.md"), prompt)
        self.assertIn(str(job_dir / "outcome.json"), prompt)
        self.assertIn("agent/7-add-delete", prompt)
        self.assertNotIn("$", prompt.replace("$MODE", ""))
        request = (job_dir / "request.md").read_text()
        self.assertIn("@alice mentioned you", request)
        argv = calls[0]["argv"]
        system = arg(argv, "--append-system-prompt")
        self.assertIn("You are @claude-bot", system)
        self.assertIn("Developer role or higher", system)
        self.assertIn(MARKER, system)
        self.assertNotIn("{{", system)
        self.assertIn("Bash(glab mr merge*)", arg(argv, "--disallowedTools"))

    def test_missing_outcome_fails(self):
        _, outcome, _, _ = self.run_job("none")
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(self.facts["reason"], "stopped_early")
        self.assertEqual(self.facts["last_message"], "done")

    def test_invalid_outcome_fails(self):
        _, outcome, _, _ = self.run_job("invalid")
        self.assertEqual(self.facts["reason"], "invalid_outcome")
        self.assertIn("not valid JSON", self.facts["detail"])

    def test_timeout_fails(self):
        self.cfg["timeout_minutes"]["write"] = 0.02  # 1.2 s
        _, outcome, _, _ = self.run_job("sleep")
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(self.facts["reason"], "timeout")
        self.assertEqual(self.facts["timeout_minutes"], 0.02)

    def test_rate_limit_resumes_session(self):
        _, outcome, calls, sleeps = self.run_job("ratelimit_then_ok")
        self.assertEqual(outcome, {"status": "ok", "summary": "resumed"})
        self.assertEqual(len(calls), 2)
        second = calls[1]["argv"]
        self.assertEqual(arg(second, "--resume"), "sess-1")
        self.assertEqual(second[1], "Continue the job.")
        self.assertEqual(sleeps, [0])

    def test_rate_limit_gives_up_after_five(self):
        _, outcome, calls, sleeps = self.run_job("ratelimit_always")
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual((len(calls), len(sleeps)), (5, 4))

    def test_write_mode_tools(self):
        _, _, calls, _ = self.run_job("ok")
        argv = calls[0]["argv"]
        self.assertEqual(arg(argv, "--permission-mode"), "acceptEdits")
        self.assertEqual(arg(argv, "--max-turns"), "200")
        tools = arg(argv, "--allowedTools").split(",")
        for t in ("Edit", "Bash(git *)", "Bash(make test)", "Bash(pytest *)", "Skill", "Agent"):
            self.assertIn(t, tools)

    def test_read_mode_tools(self):
        unit = make_unit(mode="read", triggers=[rules.trigger("assigned", ("issue", 7), "2026-12-02T09:00:00Z",
                                                              author="bob", todo_id=3)])
        job_dir, _, calls, _ = self.run_job("ok", unit=unit)
        argv = calls[0]["argv"]
        self.assertEqual(arg(argv, "--permission-mode"), "default")
        self.assertEqual(arg(argv, "--max-turns"), "60")
        tools = arg(argv, "--allowedTools").split(",")
        self.assertNotIn("Edit", tools)
        self.assertNotIn("Bash(git *)", tools)
        self.assertIn("**read** mode", (job_dir / "prompt.md").read_text())

    def test_reviewer_model_write_only(self):
        self.cfg["reviewer_model"] = "claude-opus-5-5"
        job_dir, _, calls, _ = self.run_job("ok")
        agents = json.loads(arg(calls[0]["argv"], "--agents"))
        self.assertEqual(agents["reviewer"]["model"], "claude-opus-5-5")
        self.assertIn("reviewer subagent: on (model claude-opus-5-5)", (job_dir / "prompt.md").read_text())
        _, _, calls, _ = self.run_job("ok", unit=make_unit(mode="read"))
        self.assertNotIn("--agents", calls[0]["argv"])

    def test_reviewer_model_from_env_and_on_resume(self):
        _, _, calls, _ = self.run_job("ratelimit_then_ok",
                                      extra_env={poller.REVIEWER_MODEL_ENV: "claude-sonnet-5-5"})
        for call in calls:
            self.assertEqual(json.loads(arg(call["argv"], "--agents"))["reviewer"]["model"], "claude-sonnet-5-5")

    def test_reviewer_agent_reads_repo_definition(self):
        agent = poller.reviewer_agent("m")
        self.assertIn("Reviews this job's diff", agent["description"])
        self.assertEqual(agent["tools"], ["Read", "Grep", "Glob", "Bash"])
        self.assertTrue(agent["prompt"].startswith("Review `git diff"))

    def test_mr_clones_source_branch(self):
        self.push_branch("feature-x")
        unit = make_unit("mr", iid=3, source_branch="feature-x")
        job_dir, outcome, _, _ = self.run_job("ok", unit=unit)
        self.assertEqual(outcome["status"], "ok")
        head = subprocess.run(["git", "branch", "--show-current"], cwd=job_dir / "repo",
                              capture_output=True, text=True).stdout.strip()
        self.assertEqual(head, "feature-x")
        self.assertIn("MR !3", (job_dir / "prompt.md").read_text())

    def test_mr_with_deleted_branch_falls_back_to_default(self):
        job_dir, outcome, _, _ = self.run_job("ok", unit=make_unit("mr", iid=3, source_branch="gone"))
        self.assertEqual(outcome["status"], "ok")
        self.assertTrue((job_dir / "repo" / "README").exists())

    def test_fork_mr_clones_default_branch(self):
        unit = make_unit("mr", iid=3, source_branch="feature-x", project_id=1, source_project_id=2)
        self.assertEqual(poller.job_branches(self.cfg, unit), ("feature-x", "main"))

    def test_two_jobs_same_second_get_own_dirs(self):
        a = poller.new_job_dir(self.cfg, ("issue", 1))
        b = poller.new_job_dir(self.cfg, ("issue", 1))
        self.assertNotEqual(a, b)


FAKE_DOCKER = str(ROOT / "tests" / "fixtures" / "fake_docker.py")


class DockerJobTest(JobTestBase):
    def setUp(self):
        super().setUp()
        self.cfg.update({"docker": {"context": "default", "login": True}, "docker_bin": FAKE_DOCKER,
                         "_registry": "registry.example", "_registry_image": "registry.example/g/p"})

    def docker_calls(self, job_dir):
        path = job_dir / "docker_calls.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def test_login_then_agent_sees_config_then_cleanup(self):
        job_dir, outcome, calls, _ = self.run_job("ok")
        self.assertEqual(outcome["status"], "ok")
        login = self.docker_calls(job_dir)
        self.assertEqual(login[0]["argv"], ["login", "registry.example", "-u", BOT, "--password-stdin"])
        self.assertEqual(login[0]["stdin"], "x")
        self.assertEqual(calls[0]["DOCKER_CONFIG"], str(job_dir / ".docker"))
        self.assertEqual(calls[0]["DOCKER_CONTEXT"], "default")
        self.assertTrue(calls[0]["docker_config_exists"])
        self.assertFalse((job_dir / ".docker").exists())
        self.assertIn("already logged in", arg(calls[0]["argv"], "--append-system-prompt"))

    def test_read_mode_never_logs_in(self):
        job_dir, _, calls, _ = self.run_job("ok", unit=make_unit(mode="read"))
        self.assertEqual(self.docker_calls(job_dir), [])
        self.assertIn("Bash(docker images*)", arg(calls[0]["argv"], "--allowedTools"))
        self.assertNotIn("Bash(docker *)", arg(calls[0]["argv"], "--allowedTools").split(","))

    def test_cleanup_even_when_the_job_fails(self):
        job_dir, outcome, _, _ = self.run_job("none")
        self.assertEqual(outcome["status"], "failed")
        self.assertFalse((job_dir / ".docker").exists())

    def test_login_failure_fails_without_running_claude(self):
        with mock.patch.dict(os.environ, {"FAKE_DOCKER_RC": "1"}):
            job_dir, outcome, calls, _ = self.run_job("ok")
        self.assertEqual(self.facts["reason"], "registry_login_failed")
        self.assertIn("unauthorized", self.facts["detail"])
        self.assertEqual(calls, [])

    def test_docker_off_renders_no_notes(self):
        self.cfg["docker"] = None
        job_dir, _, calls, _ = self.run_job("ok")
        system = arg(calls[0]["argv"], "--append-system-prompt")
        self.assertNotIn("Docker", system)
        self.assertNotIn("{{", system)
        self.assertEqual(self.docker_calls(job_dir), [])


class ToolsTest(unittest.TestCase):
    def test_docker_rules(self):
        cfg = {"test_command": "make test", "allowed_test_commands": [], "allowed_commands": ["chmod *"],
               "docker": {"context": "default"}}
        write = poller.allowed_tools("write", cfg, Path("/w/job"))
        read = poller.allowed_tools("read", cfg, Path("/w/job"))
        self.assertIn("Bash(docker *)", write)
        self.assertIn("Bash(chmod *)", write)
        self.assertNotIn("Bash(docker *)", read)
        self.assertNotIn("Bash(chmod *)", read)
        self.assertIn("Bash(docker images*)", read)

    def test_read_is_read_only(self):
        cfg = {"test_command": "make test", "allowed_test_commands": ["pytest *"]}
        tools = poller.allowed_tools("read", cfg, Path("/w/job"))
        for t in ("Edit", "Bash(git *)", "Bash(make test)"):
            self.assertNotIn(t, tools)
        self.assertIn("Edit(//w/job/*)", tools)  # drafts and outcome, not the clone
        self.assertNotIn("Edit(//w/job/**)", tools)
        self.assertIn("Bash(glab *)", tools)
        self.assertIn("Edit(//w/job/**)", poller.allowed_tools("write", cfg, Path("/w/job")))


# -- in-memory GitLab -------------------------------------------------------------

def raw_item(kind, iid, author="alice", assignees=(), reviewers=(), created="2026-12-01T00:00:00Z",
             updated="2026-12-06T13:00:00Z", description="", state="opened"):
    return {"iid": iid, "title": "T%d" % iid, "state": state, "author": {"username": author},
            "created_at": created, "updated_at": updated, "description": description,
            "assignees": [{"username": a} for a in assignees], "reviewers": [{"username": r} for r in reviewers],
            "source_branch": "feature" if kind == "mr" else None, "labels": []}


def rnote(nid, author, at, body):
    return {"id": nid, "author": {"username": author, "id": USER_IDS.get(author, 99)}, "created_at": at,
            "body": body, "system": False}


def raw_todo(tid, action, kind="issue", iid=1, author="alice", note_id=None, at="2026-12-06T13:00:00Z"):
    path = "issues" if kind == "issue" else "merge_requests"
    return {"id": tid, "action_name": action, "target_type": "Issue" if kind == "issue" else "MergeRequest",
            "target": {"iid": iid},
            "target_url": "https://gl/g/p/-/%s/%d%s" % (path, iid, "#note_%d" % note_id if note_id else ""),
            "author": {"username": author, "id": USER_IDS.get(author, 99)}, "body": "", "created_at": at}


USER_IDS = {"alice": 1, "bob": 2, "guest": 3, BOT: 50}
LEVELS = {1: 30, 2: 40, 3: 20, 50: 30}


class FakeGlab:
    def __init__(self, items=(), discussions=None, todos=()):
        self.items = {(k, it["iid"]): it for k, it in items}
        self.disc = discussions or {}
        self.todo_list = list(todos)
        self.writes = []
        self.lock = threading.Lock()
        self.next_note = 1000

    def _w(self, *rec):
        with self.lock:
            self.writes.append(rec)

    def todos(self):
        return [t for t in self.todo_list if t["id"] not in {w[1] for w in self.writes if w[0] == "done"}]

    def list_updated(self, kind, since_iso):
        since = rules.parse_ts(since_iso)
        return [v for (k, _), v in self.items.items() if k == kind and rules.parse_ts(v["updated_at"]) > since]

    def get_item(self, kind, iid):
        return self.items[(kind, iid)]

    def discussions(self, kind, iid):
        return self.disc.get((kind, iid), [])

    def access_level(self, user_id):
        return LEVELS.get(user_id, 0)

    def user_id(self, username):
        return USER_IDS.get(username)

    def _add(self, kind, iid, did, body):
        with self.lock:
            self.next_note += 1
            n = rnote(self.next_note, BOT, "2026-12-06T14:00:00Z", rules.agent_text(body))
        threads = self.disc.setdefault((kind, iid), [])
        for d in threads:
            if d["id"] == did:
                d["notes"].append(n)
                return n
        threads.append({"id": did or "new-%d" % n["id"], "individual_note": did is None, "notes": [n]})
        return n

    def comment(self, kind, iid, body):
        self._w("comment", kind, iid, rules.agent_text(body))
        return self._add(kind, iid, None, body)

    def reply(self, kind, iid, did, body):
        self._w("reply", kind, iid, did, rules.agent_text(body))
        return self._add(kind, iid, did, body)

    def mark_todo_done(self, tid):
        self._w("done", tid)

    def award_emoji(self, kind, iid, note_id=None, name="eyes"):
        self._w("emoji", kind, iid, note_id, name)


def cfg_for(tmp, **kw):
    cfg = dict(poller.DEFAULTS, gitlab_url="https://gitlab.example", project_id=1, project_path="g/p",
               default_branch="main", work_dir=str(tmp), test_command="t", _user=BOT,
               _user_info={"username": BOT, "id": 50})
    cfg.update(kw)
    return cfg


def scheduler(cfg, gl, now="2026-12-06T12:00:00Z"):
    state = poller.StateStore(Path(cfg["work_dir"]) / "state.json", rules.parse_ts(now))
    return poller.Scheduler(cfg, gl, state, poller.Directors(gl, cfg)), state


T_JOB = rules.parse_ts("2026-12-06T14:00:00Z")


class GatherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = cfg_for(self.tmp)

    def gather(self, gl, running=()):
        _, state = scheduler(self.cfg, gl)
        return poller.gather(self.cfg, gl, state, poller.Directors(gl, self.cfg), running), state

    def test_todo_mention_becomes_a_unit_with_its_thread(self):
        gl = FakeGlab(items=[("issue", raw_item("issue", 1, updated="2026-12-01T00:00:00Z"))],
                      discussions={("issue", 1): [{"id": "d1", "individual_note": False, "notes": [
                          rnote(10, "alice", "2026-12-06T12:30:00Z", "@claude-bot why?")]}]},
                      todos=[raw_todo(5, "mentioned", note_id=10)])
        (units, refusals, ignored), _ = self.gather(gl)
        self.assertEqual((len(units), refusals, ignored), (1, [], []))
        t = units[0]["triggers"][0]
        self.assertEqual((t["type"], t["discussion_id"], t["todo_ids"]), ("mention", "d1", [5]))

    def test_scan_finds_reply_without_todo(self):
        gl = FakeGlab(items=[("mr", raw_item("mr", 2))],
                      discussions={("mr", 2): [{"id": "d1", "individual_note": False, "notes": [
                          rnote(10, BOT, "2026-12-06T11:00:00Z", "my answer" + MARKER),
                          rnote(11, "bob", "2026-12-06T12:30:00Z", "but what about X?")]}]})
        (units, _, _), _ = self.gather(gl)
        self.assertEqual([(u["target"], u["triggers"][0]["type"]) for u in units], [(("mr", 2), "reply")])

    def test_old_comments_before_watching_are_ignored(self):
        gl = FakeGlab(items=[("issue", raw_item("issue", 1, assignees=[BOT]))],
                      discussions={("issue", 1): [{"id": "d1", "individual_note": True, "notes": [
                          rnote(10, "alice", "2026-12-06T11:00:00Z", "before the poller started")]}]})
        (units, _, _), state = self.gather(gl)
        self.assertEqual(units, [])

    def test_non_director_refused_and_unsupported_ignored(self):
        gl = FakeGlab(items=[("issue", raw_item("issue", 1, updated="2026-12-01T00:00:00Z")),
                             ("mr", raw_item("mr", 9, updated="2026-12-01T00:00:00Z"))],
                      todos=[raw_todo(5, "mentioned", author="guest"), raw_todo(6, "marked"),
                             raw_todo(7, "build_failed", kind="mr", iid=9)])
        (units, refusals, ignored), _ = self.gather(gl)
        self.assertEqual(units, [])
        self.assertEqual([t["author"] for t in refusals], ["guest"])
        self.assertEqual(sorted(ignored), [6, 7])  # 7: build_failed on someone else's MR

    def test_one_broken_target_does_not_stop_the_others(self):
        from agent.glab import GlabError
        gl = FakeGlab(items=[("issue", raw_item("issue", 1, updated="2026-12-01T00:00:00Z"))],
                      todos=[raw_todo(5, "assigned", iid=1), raw_todo(6, "assigned", iid=2),
                             raw_todo(7, "assigned", iid=3)])
        real = gl.get_item

        def get_item(kind, iid):
            if iid == 2:
                raise GlabError(404, "gone", "x")
            if iid == 3:
                raise GlabError(500, "oops", "x")
            return real(kind, iid)

        gl.get_item = get_item
        (units, _, ignored), state = self.gather(gl)
        self.assertEqual([u["target"] for u in units], [("issue", 1)])
        self.assertEqual(ignored, [6])
        self.assertEqual(state.pending_targets(), [("issue", 3)])

    def test_running_target_is_kept_pending(self):
        gl = FakeGlab(items=[("issue", raw_item("issue", 1))], todos=[raw_todo(5, "assigned")])
        (units, _, _), state = self.gather(gl, running={("issue", 1)})
        self.assertEqual(units, [])
        self.assertEqual(state.pending_targets(), [("issue", 1)])


class TickTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = cfg_for(self.tmp)

    def gl_with_mention(self, iid=1, tid=5, note_id=10):
        return FakeGlab(items=[("issue", raw_item("issue", iid, updated="2026-12-01T00:00:00Z"))],
                        discussions={("issue", iid): [{"id": "d1", "individual_note": False, "notes": [
                            rnote(note_id, "alice", "2026-12-06T12:30:00Z", "@claude-bot why?")]}]},
                        todos=[raw_todo(tid, "mentioned", iid=iid, note_id=note_id)])

    def run_tick(self, gl, job, dry_run=False):
        sched, state = scheduler(self.cfg, gl)
        with mock.patch.object(poller, "run_job", side_effect=job):
            started = sched.tick(dry_run=dry_run)
            sched.wait()
        sched.pool.shutdown()
        return started, state

    def test_dry_run_makes_no_writes(self):
        gl = self.gl_with_mention()
        units, state = self.run_tick(gl, None, dry_run=True)
        self.assertEqual(len(units), 1)
        self.assertEqual(gl.writes, [])
        self.assertFalse((self.tmp / "state.json").exists())

    def test_agent_reply_counts_and_todo_done(self):
        gl = self.gl_with_mention()

        def job(cfg, unit, sleep=None):
            gl.reply("issue", 1, "d1", "Because Y.")
            return None, {"status": "ok", "summary": "answered"}, None

        _, state = self.run_tick(gl, job)
        kinds = [w[0] for w in gl.writes]
        self.assertEqual(kinds, ["emoji", "reply", "done"])
        self.assertEqual(gl.writes[0][3], 10)  # 👀 on the request note
        saved = json.loads((self.tmp / "state.json").read_text())
        self.assertEqual(saved["handled"]["issue:1"], "2026-12-06T12:30:00+00:00")
        self.assertIn("issue:1", saved["pending"])

    def test_fallback_reply_when_agent_posted_nothing(self):
        gl = self.gl_with_mention()
        self.run_tick(gl, lambda cfg, unit, sleep=None: (None, {"status": "ok", "summary": "Fixed in !4."}, None))
        replies = [w for w in gl.writes if w[0] == "reply"]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0][3], "d1")
        self.assertTrue(replies[0][4].startswith("Fixed in !4."))
        self.assertTrue(replies[0][4].endswith(MARKER))

    def test_no_reply_posts_nothing(self):
        gl = self.gl_with_mention()
        self.run_tick(gl, lambda cfg, unit, sleep=None: (None, {"status": "no_reply", "summary": "thanks"}, None))
        self.assertEqual([w[0] for w in gl.writes], ["emoji", "done"])

    def test_failure_diagnosis_in_thread(self):
        gl = self.gl_with_mention()
        facts = {"reason": "stopped_early", "nudges": 3, "steps": ["Skill security-review"],
                 "last_message": "# Security review", "denied": [],
                 "unpushed": {"branch": "agent/1-x", "commits": ["b3d9737 Validate names"], "dirty": False,
                              "branch_on_origin": False},
                 "job_dir": "/w/jobs/j", "num_turns": 28, "cost_usd": 0.32, "duration_s": 77}
        self.run_tick(gl, lambda cfg, unit, sleep=None: (None, {"status": "failed", "summary": "x"}, facts))
        reply = [w for w in gl.writes if w[0] == "reply"][0]
        self.assertEqual(reply[3], "d1")
        self.assertIn("ended its session before finishing", reply[4])
        self.assertIn("b3d9737", reply[4])
        self.assertIn("Mention @claude-bot again", reply[4])
        self.assertIn(("done", 5), gl.writes)

    def test_poller_exception_replies(self):
        gl = self.gl_with_mention()

        def boom(cfg, unit, sleep=None):
            raise RuntimeError("boom")

        self.run_tick(gl, boom)
        self.assertIn("boom", [w for w in gl.writes if w[0] == "reply"][0][4])

    def test_assignment_without_thread_comments_at_assigner(self):
        gl = FakeGlab(items=[("issue", raw_item("issue", 1, assignees=[BOT], updated="2026-12-01T00:00:00Z"))],
                      todos=[raw_todo(5, "assigned", author="bob")])
        seen = []

        def job(cfg, unit, sleep=None):
            seen.append(unit["mode"])
            return None, {"status": "waiting", "summary": "Plan posted."}, None

        self.run_tick(gl, job)
        self.assertEqual(seen, ["read"])
        self.assertIn(("emoji", "issue", 1, None, "eyes"), gl.writes)
        comment = [w for w in gl.writes if w[0] == "comment"][0]
        self.assertTrue(comment[3].startswith("@bob Plan posted."))

    def test_refusal(self):
        gl = FakeGlab(items=[("issue", raw_item("issue", 1, updated="2026-12-01T00:00:00Z"))],
                      discussions={("issue", 1): [{"id": "d1", "individual_note": False, "notes": [
                          rnote(10, "guest", "2026-12-06T12:30:00Z", "@claude-bot do it")]}]},
                      todos=[raw_todo(5, "mentioned", author="guest", note_id=10)])
        started, _ = self.run_tick(gl, None)
        self.assertEqual(started, [])
        reply = [w for w in gl.writes if w[0] == "reply"][0]
        self.assertIn("Sorry @guest", reply[4])
        self.assertIn(("done", 5), gl.writes)
        self.cfg["reply_to_unauthorized"] = False
        gl2 = FakeGlab(items=gl.items.items() and [("issue", raw_item("issue", 1, updated="2026-12-01T00:00:00Z"))],
                       discussions=gl.disc, todos=[raw_todo(6, "mentioned", author="guest", note_id=10)])
        self.run_tick(gl2, None)
        self.assertEqual([w[0] for w in gl2.writes], ["done"])

    def test_parallel_targets_one_job_per_target(self):
        self.cfg["max_concurrent_jobs"] = 2
        gl = FakeGlab(items=[("issue", raw_item("issue", i, updated="2026-12-01T00:00:00Z")) for i in (1, 2, 3)],
                      todos=[raw_todo(10 + i, "mentioned", iid=i) for i in (1, 2, 3)])
        sched, state = scheduler(self.cfg, gl)
        gate = threading.Event()
        active, peak = [], []

        def job(cfg, unit, sleep=None):
            active.append(unit["target"])
            peak.append(len(active))
            gate.wait(5)
            active.remove(unit["target"])
            return None, {"status": "no_reply"}, None

        with mock.patch.object(poller, "run_job", side_effect=job):
            started = sched.tick()
            self.assertEqual([u["target"] for u in started], [("issue", 1), ("issue", 2)])
            # A second tick while both run: issue 3 has no free slot, 1 and 2 are busy.
            self.assertEqual(sched.tick(), [])
            self.assertEqual(sorted(state.pending_targets()), [("issue", 1), ("issue", 2), ("issue", 3)])
            gate.set()
            sched.wait()
            third = sched.tick()
            sched.wait()
        sched.pool.shutdown()
        self.assertEqual([u["target"] for u in third], [("issue", 3)])
        self.assertEqual(max(peak), 2)

    def test_unchanged_listed_item_is_not_reexamined(self):
        gl = FakeGlab(items=[("issue", raw_item("issue", 1, updated="2099-01-01T00:00:00Z"))])
        sched, state = scheduler(self.cfg, gl)
        reads = []
        real = gl.discussions
        gl.discussions = lambda kind, iid: reads.append(iid) or real(kind, iid)
        sched.tick()
        sched.tick()
        gl.items[("issue", 1)]["updated_at"] = "2099-01-02T00:00:00Z"
        sched.tick()
        sched.pool.shutdown()
        self.assertEqual(reads, [1, 1])

    def test_capped_target_is_not_examined(self):
        self.cfg["max_jobs_per_item_per_hour"] = 1
        gl = self.gl_with_mention()
        sched, state = scheduler(self.cfg, gl)
        sched.history[("issue", 1)] = [rules.iso(poller.now_utc())]
        self.assertEqual(sched.tick(), [])
        sched.pool.shutdown()
        self.assertEqual(state.pending_targets(), [("issue", 1)])
        self.assertEqual(gl.writes, [])

    def test_handled_note_does_not_run_twice(self):
        gl = self.gl_with_mention()
        sched, state = scheduler(self.cfg, gl)
        runs = []

        def job(cfg, unit, sleep=None):
            runs.append(unit["target"])
            return None, {"status": "ok", "summary": "done"}, None

        with mock.patch.object(poller, "run_job", side_effect=job):
            sched.tick()
            sched.wait()
            self.assertEqual(sched.tick(), [])
            sched.wait()
        sched.pool.shutdown()
        self.assertEqual(runs, [("issue", 1)])


class StateStoreTest(unittest.TestCase):
    def test_round_trip_and_missing_file(self):
        path = Path(tempfile.mkdtemp()) / "state.json"
        now = rules.parse_ts("2026-12-06T12:00:00Z")
        s = poller.StateStore(path, now)
        self.assertEqual(s.handled_since(("issue", 1)), "2026-12-06T12:00:00+00:00")
        self.assertIsNone(s.handled(("issue", 1)))
        s.consume(("issue", 1), [{"created_at": "2026-12-06T13:00:00Z"}])
        s.add_pending(("mr", 4))
        s.add_pending(("mr", 4))
        s.save()
        s2 = poller.StateStore(path, rules.parse_ts("2026-12-07T00:00:00Z"))
        self.assertEqual(s2.handled(("issue", 1)), "2026-12-06T13:00:00+00:00")
        self.assertEqual(s2.pending_targets(), [("mr", 4)])
        self.assertEqual(s2.data["watch_since"], "2026-12-06T12:00:00+00:00")
        s2.discard_pending(("mr", 4))
        self.assertEqual(s2.pending_targets(), [])

    def test_unreadable_file_starts_fresh(self):
        path = Path(tempfile.mkdtemp()) / "state.json"
        for bad in ("{bad", "[]", "null"):
            path.write_text(bad)
            s = poller.StateStore(path, rules.parse_ts("2026-12-06T12:00:00Z"))
            self.assertEqual(s.data["handled"], {})


class DirectorsTest(unittest.TestCase):
    def test_levels_cached_and_excludes(self):
        gl = FakeGlab()
        calls = []
        real = gl.access_level
        gl.access_level = lambda uid: calls.append(uid) or real(uid)
        d = poller.Directors(gl, {"min_access_level": 30})
        self.assertTrue(d("alice", 1))
        self.assertTrue(d("alice", 1))
        self.assertFalse(d("guest"))  # Reporter; id looked up by name
        self.assertFalse(d("nobody"))  # no such user
        self.assertFalse(d(None))
        self.assertEqual(calls, [1, 3])


class StartupTest(unittest.TestCase):
    def gl(self, user="claude-bot", **project):
        gl = FakeGlab()
        gl.current_user = lambda: {"username": user, "id": 50, "name": "Claude"}
        gl.project_info = lambda: project
        return gl

    def test_user_and_registry(self):
        cfg = cfg_for(Path("/w"), docker={"context": "default"})
        poller.startup(cfg, self.gl(container_registry_image_prefix="registry.example/g/p",
                                    container_registry_access_level="enabled"))
        self.assertEqual((cfg["_user"], cfg["_registry"], cfg["_registry_image"]),
                         (BOT, "registry.example", "registry.example/g/p"))
        cfg = cfg_for(Path("/w"), docker={"context": "default"})
        poller.startup(cfg, self.gl(container_registry_image_prefix="r/g/p",
                                    container_registry_access_level="disabled"))
        self.assertNotIn("_registry", cfg)

    def test_agent_username_must_match(self):
        with self.assertRaises(SystemExit):
            poller.startup(cfg_for(Path("/w"), agent_username="claude-bot"), self.gl(user="alice"))

    def test_identity_env(self):
        base = {"PATH": "/bin"}
        cfg = {"gitlab_url": "https://gitlab.example",
               "_user_info": {"username": BOT, "name": "Claude Bot", "email": "bot@x", "commit_email": "c@x"}}
        env = poller.identity_env(cfg, base)
        self.assertEqual((env["GIT_AUTHOR_NAME"], env["GIT_AUTHOR_EMAIL"], env["GIT_COMMITTER_EMAIL"]),
                         ("Claude Bot", "c@x", "c@x"))
        env = poller.identity_env({"gitlab_url": "https://gitlab.example", "_user_info": {"username": BOT}}, base)
        self.assertEqual(env["GIT_AUTHOR_EMAIL"], "claude-bot@noreply.gitlab.example")


class ConfigTest(unittest.TestCase):
    def test_obsolete_keys_and_plan_first(self):
        tmp = Path(tempfile.mkdtemp())
        base = {"gitlab_url": "x", "project_id": 1, "project_path": "g/p", "default_branch": "main",
                "work_dir": "~/w", "test_command": "t", "approvers": ["a"], "max_turns": {"write": 10}}
        (tmp / "c.json").write_text(json.dumps(base))
        cfg = poller.load_config(str(tmp / "c.json"))
        self.assertEqual(cfg["max_turns"], {"read": 60, "write": 10})
        self.assertEqual(cfg["min_access_level"], 30)
        (tmp / "c.json").write_text(json.dumps(dict(base, plan_first="never")))
        with self.assertRaises(SystemExit):
            poller.load_config(str(tmp / "c.json"))

    def test_plan_first_always_in_system_prompt(self):
        cfg = cfg_for(Path("/w"), plan_first="always", followup_labels=["triage", "tech debt"])
        values = poller.template_values(cfg, make_unit(), "/j", "agent/7-x")
        system = poller.render_system(values)
        self.assertIn("Before changing code for any new piece of work", system)
        self.assertIn("--label triage --label 'tech debt' --yes", system)
        self.assertIn("at most 5 child issues", system)
        self.assertNotIn("{{", system)


class InstallHomeTest(unittest.TestCase):
    def test_merges_settings(self):
        dest = Path(tempfile.mkdtemp())
        (dest / "settings.json").write_text(json.dumps(
            {"env": {"ANTHROPIC_BASE_URL": "https://llm.internal"}, "permissions": {"deny": ["Foo"]}}))
        poller.install_home(dest)
        s = json.loads((dest / "settings.json").read_text())
        self.assertEqual(s["env"]["ANTHROPIC_BASE_URL"], "https://llm.internal")
        self.assertEqual(set(s["permissions"]["deny"]), {"Foo", "WebFetch", "WebSearch"})
        for skill in ("plan-issue", "answer-question", "review-mr", "fix-pipeline"):
            self.assertTrue((dest / "skills" / skill / "SKILL.md").exists(), skill)
        self.assertTrue((dest / "hooks" / "require-outcome.py").exists())
        s["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "other"}]})
        (dest / "settings.json").write_text(json.dumps(s))
        poller.install_home(dest)
        s = json.loads((dest / "settings.json").read_text())
        cmds = [h["command"] for e in s["hooks"]["Stop"] for h in e["hooks"]]
        self.assertEqual(len(cmds), 2)


class StdlibOnlyTest(unittest.TestCase):
    STDLIB_39 = {"argparse", "json", "os", "re", "shutil", "signal", "string", "subprocess", "sys",
                 "time", "datetime", "pathlib", "collections", "urllib", "threading", "concurrent", "shlex"}

    def files(self):
        return list((ROOT / "agent").glob("*.py")) + [ROOT / "claude-home" / "hooks" / "require-outcome.py"]

    def test_agent_imports_only_stdlib(self):
        stdlib = getattr(sys, "stdlib_module_names", self.STDLIB_39)
        for path in self.files():
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                else:
                    continue
                for name in names:
                    top = name.split(".")[0]
                    self.assertTrue(top in stdlib or top == "agent", "%s imports %s" % (path.name, name))

    def test_no_39_incompatible_syntax(self):
        if sys.version_info < (3, 10):
            return
        for path in self.files():
            ast.parse(path.read_text(), feature_version=(3, 9))


if __name__ == "__main__":
    unittest.main()
