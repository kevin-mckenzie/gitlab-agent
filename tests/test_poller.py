"""Job runner and tick tests with a fake claude and an in-memory GitLab. No model, no network."""
import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent import poller, rules
from agent.rules import MARKER, Action

ROOT = Path(__file__).resolve().parent.parent
FAKE_CLAUDE = str(ROOT / "tests" / "fixtures" / "fake_claude.py")


def git(*args, cwd=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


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
            "approvers": ["alice"], "work_dir": str(self.tmp / "work"),
            "test_command": "make test", "allowed_test_commands": ["pytest *"],
            "scoped_test_hint": "pytest tests/test_x.py",
            "claude_bin": FAKE_CLAUDE, "rate_limit_cooldown_seconds": 0,
            "claude_config_dir": str(self.tmp / "claude-home"),
        }))

    def _write_cfg(self, data):
        p = self.tmp / "cfg.json"
        p.write_text(json.dumps(data))
        return str(p)

    def run_job(self, mode, kind="plan", item=None, extra_env=None):
        item = item or {"kind": "issue", "iid": 7, "title": "Add DELETE", "source_branch": None}
        env = {**os.environ, "FAKE_MODE": mode, "GITLAB_TOKEN": "x"}
        env.pop(poller.REVIEWER_MODEL_ENV, None)
        env.update(extra_env or {})
        sleeps = []
        job_dir, outcome, self.facts = poller.run_job(self.cfg, Action(kind, item, "planning"),
                                                      base_env=env, sleep=sleeps.append)
        calls = [json.loads(line) for line in (job_dir / "calls.jsonl").read_text().splitlines()] \
            if (job_dir / "calls.jsonl").exists() else []
        return job_dir, outcome, calls, sleeps


class RunJobTest(JobTestBase):
    def test_ok(self):
        job_dir, outcome, calls, _ = self.run_job("ok")
        self.assertEqual(outcome["status"], "ok")
        self.assertIsNone(self.facts)
        job = json.loads((job_dir / "job.json").read_text())
        self.assertEqual((job["kind"], job["iid"], job["max_stop_nudges"]), ("plan", 7, 3))
        self.assertTrue((job_dir / "repo" / "README").exists())
        self.assertEqual(calls[0]["cwd"], str(job_dir / "repo"))
        prompt = (job_dir / "prompt.md").read_text()
        self.assertIn("issue #7", prompt)
        self.assertIn(str(job_dir / "outcome.json"), prompt)
        argv = calls[0]["argv"]
        system = argv[argv.index("--append-system-prompt") + 1]
        self.assertIn("Approvers: alice", system)
        self.assertIn(MARKER, system)
        self.assertNotIn("{{", system)

    def test_missing_outcome_fails(self):
        _, outcome, _, _ = self.run_job("none")
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(self.facts["reason"], "stopped_early")
        self.assertEqual(self.facts["last_message"], "done")

    def test_invalid_outcome_fails(self):
        _, outcome, _, _ = self.run_job("invalid")
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(self.facts["reason"], "invalid_outcome")
        self.assertIn("not valid JSON", self.facts["detail"])

    def test_timeout_fails(self):
        self.cfg["timeout_minutes"]["plan"] = 0.02  # 1.2 s
        _, outcome, _, _ = self.run_job("sleep")
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(self.facts["reason"], "timeout")
        self.assertEqual(self.facts["timeout_minutes"], 0.02)

    def test_rate_limit_resumes_session(self):
        _, outcome, calls, sleeps = self.run_job("ratelimit_then_ok")
        self.assertEqual(outcome, {"status": "ok", "summary": "resumed"})
        self.assertEqual(len(calls), 2)
        second = calls[1]["argv"]
        self.assertEqual(second[second.index("--resume") + 1], "sess-1")
        self.assertEqual(second[1], "Continue the job.")
        self.assertEqual(sleeps, [0])

    def test_rate_limit_gives_up_after_five(self):
        _, outcome, calls, sleeps = self.run_job("ratelimit_always")
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(len(calls), 5)
        self.assertEqual(len(sleeps), 4)

    def test_implement_branch_and_tools(self):
        job_dir, _, calls, _ = self.run_job("ok", kind="implement")
        argv = calls[0]["argv"]
        self.assertIn("on branch agent/7-add-delete", (job_dir / "prompt.md").read_text())
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "acceptEdits")
        tools = argv[argv.index("--allowedTools") + 1].split(",")
        for t in ("Edit", "Bash(git *)", "Bash(make test)", "Bash(pytest *)", "Skill", "Agent"):
            self.assertIn(t, tools)

    def agents_arg(self, argv):
        if "--agents" not in argv:
            return None
        return json.loads(argv[argv.index("--agents") + 1])

    def test_reviewer_model_from_config(self):
        self.cfg["reviewer_model"] = "claude-opus-5-5"
        job_dir, _, calls, _ = self.run_job("ok", kind="implement")
        agents = self.agents_arg(calls[0]["argv"])
        self.assertEqual(agents["reviewer"]["model"], "claude-opus-5-5")
        self.assertIn("Read", agents["reviewer"]["tools"])
        self.assertTrue(agents["reviewer"]["prompt"])
        self.assertIn("reviewer subagent: on (model claude-opus-5-5)", (job_dir / "prompt.md").read_text())

    def test_reviewer_model_from_env(self):
        job_dir, _, calls, _ = self.run_job(
            "ok", kind="implement", extra_env={poller.REVIEWER_MODEL_ENV: "claude-sonnet-5-5"})
        self.assertEqual(self.agents_arg(calls[0]["argv"])["reviewer"]["model"], "claude-sonnet-5-5")

    def test_reviewer_model_config_beats_env(self):
        self.cfg["reviewer_model"] = "claude-opus-5-5"
        _, _, calls, _ = self.run_job(
            "ok", kind="implement", extra_env={poller.REVIEWER_MODEL_ENV: "claude-sonnet-5-5"})
        self.assertEqual(self.agents_arg(calls[0]["argv"])["reviewer"]["model"], "claude-opus-5-5")

    def test_reviewer_model_on_feedback_and_resume(self):
        self.cfg["reviewer_model"] = "claude-opus-5-5"
        seed = self.tmp / "seed"
        git("checkout", "-b", "agent/7-x", cwd=seed)
        git("push", str(self.tmp / "remote" / "g" / "p.git"), "agent/7-x", cwd=seed)
        item = {"kind": "mr", "iid": 4, "title": "x", "source_branch": "agent/7-x"}
        _, _, calls, _ = self.run_job("ratelimit_then_ok", kind="feedback", item=item)
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(self.agents_arg(call["argv"])["reviewer"]["model"], "claude-opus-5-5")

    def test_no_reviewer_model(self):
        job_dir, _, calls, _ = self.run_job("ok", kind="implement")
        self.assertIsNone(self.agents_arg(calls[0]["argv"]))
        self.assertIn("reviewer subagent: off", (job_dir / "prompt.md").read_text())

    def test_plan_never_gets_reviewer(self):
        self.cfg["reviewer_model"] = "claude-opus-5-5"
        _, _, calls, _ = self.run_job("ok", kind="plan")
        self.assertIsNone(self.agents_arg(calls[0]["argv"]))

    def test_reviewer_agent_reads_repo_definition(self):
        agent = poller.reviewer_agent("m")
        self.assertIn("Reviews this job's diff", agent["description"])
        self.assertEqual(agent["tools"], ["Read", "Grep", "Glob", "Bash"])
        self.assertTrue(agent["prompt"].startswith("Review `git diff"))
        self.assertNotIn("---", agent["prompt"])

    def test_feedback_clones_mr_branch(self):
        seed = self.tmp / "seed"
        git("checkout", "-b", "agent/7-x", cwd=seed)
        git("push", str(self.tmp / "remote" / "g" / "p.git"), "agent/7-x", cwd=seed)
        item = {"kind": "mr", "iid": 3, "title": "MR", "source_branch": "agent/7-x"}
        job_dir, outcome, _, _ = self.run_job("ok", kind="feedback", item=item)
        self.assertEqual(outcome["status"], "ok")
        head = subprocess.run(["git", "branch", "--show-current"], cwd=job_dir / "repo",
                              capture_output=True, text=True).stdout.strip()
        self.assertEqual(head, "agent/7-x")
        self.assertIn("MR !3", (job_dir / "prompt.md").read_text())


FAKE_DOCKER = str(ROOT / "tests" / "fixtures" / "fake_docker.py")


class DockerJobTest(JobTestBase):
    def setUp(self):
        super().setUp()
        self.cfg.update({"docker": {"context": "default", "login": True}, "docker_bin": FAKE_DOCKER,
                         "_user": "alice", "_registry": "registry.example",
                         "_registry_image": "registry.example/g/p"})

    def docker_calls(self, job_dir):
        path = job_dir / "docker_calls.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def test_login_then_agent_sees_config_then_cleanup(self):
        job_dir, outcome, calls, _ = self.run_job("ok", kind="implement")
        self.assertEqual(outcome["status"], "ok")
        login = self.docker_calls(job_dir)
        self.assertEqual(len(login), 1)
        self.assertEqual(login[0]["argv"], ["login", "registry.example", "-u", "alice", "--password-stdin"])
        self.assertEqual(login[0]["stdin"], "x")  # the job's GITLAB_TOKEN
        self.assertEqual(login[0]["DOCKER_CONFIG"], str(job_dir / ".docker"))
        self.assertEqual(calls[0]["DOCKER_CONFIG"], str(job_dir / ".docker"))
        self.assertEqual(calls[0]["DOCKER_CONTEXT"], "default")
        self.assertTrue(calls[0]["docker_config_exists"])
        self.assertFalse((job_dir / ".docker").exists())
        argv = calls[0]["argv"]
        system = argv[argv.index("--append-system-prompt") + 1]
        self.assertIn("registry.example/g/p", system)
        self.assertIn("already logged in", system)

    def test_cleanup_even_when_the_job_fails(self):
        job_dir, outcome, _, _ = self.run_job("none", kind="implement")
        self.assertEqual(outcome["status"], "failed")
        self.assertFalse((job_dir / ".docker").exists())

    def test_login_failure_blocks_without_running_claude(self):
        os.environ["FAKE_DOCKER_RC"] = "1"
        try:
            job_dir, outcome, calls, _ = self.run_job("ok", kind="implement")
        finally:
            del os.environ["FAKE_DOCKER_RC"]
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(self.facts["reason"], "registry_login_failed")
        self.assertIn("unauthorized", self.facts["detail"])
        self.assertEqual(calls, [])
        self.assertFalse((job_dir / ".docker").exists())

    def test_no_login_without_registry(self):
        self.cfg.pop("_registry")
        self.cfg.pop("_registry_image")
        job_dir, outcome, calls, _ = self.run_job("ok", kind="implement")
        self.assertEqual(self.docker_calls(job_dir), [])
        self.assertEqual(calls[0]["DOCKER_CONTEXT"], "default")
        self.assertIsNone(calls[0]["DOCKER_CONFIG"])

    def test_docker_off_renders_no_notes(self):
        self.cfg["docker"] = None
        job_dir, _, calls, _ = self.run_job("ok", kind="implement")
        argv = calls[0]["argv"]
        system = argv[argv.index("--append-system-prompt") + 1]
        self.assertNotIn("Docker", system)
        self.assertNotIn("{{", system)
        self.assertEqual(self.docker_calls(job_dir), [])


class ToolsTest(unittest.TestCase):
    def test_docker_rules(self):
        cfg = {"test_command": "make test", "allowed_test_commands": [], "allowed_commands": ["chmod *"],
               "docker": {"context": "default"}}
        impl = poller.allowed_tools("implement", cfg, Path("/w/job"))
        plan = poller.allowed_tools("plan", cfg, Path("/w/job"))
        self.assertIn("Bash(docker *)", impl)
        self.assertIn("Bash(chmod *)", impl)
        self.assertNotIn("Bash(docker *)", plan)
        self.assertNotIn("Bash(chmod *)", plan)
        self.assertIn("Bash(docker images*)", plan)
        cfg["docker"] = None
        self.assertFalse([t for t in poller.allowed_tools("implement", cfg, Path("/w")) if "docker" in t])
        self.assertFalse([t for t in poller.allowed_tools("plan", cfg, Path("/w")) if "docker" in t])

    def test_plan_is_read_only(self):
        cfg = {"test_command": "make test", "allowed_test_commands": ["pytest *"]}
        tools = poller.allowed_tools("plan", cfg, Path("/w/job"))
        self.assertNotIn("Edit", tools)
        self.assertNotIn("Bash(git *)", tools)
        self.assertNotIn("Bash(make test)", tools)
        self.assertIn("Edit(//w/job/**)", tools)
        self.assertIn("Bash(glab *)", tools)


class FakeGlab:
    """In-memory GitLab for tick/execute tests."""

    def __init__(self, issues=(), mrs=(), notes=None, events=None):
        self.items = {("issue", i["iid"]): i for i in issues}
        self.items.update({("mr", m["iid"]): m for m in mrs})
        self.note_map = notes or {}
        self.event_map = events or {}
        self.writes = []
        self.agent_prefix = True

    def list_items(self, kind, label):
        return [v for (k, _), v in self.items.items() if k == kind and label in v["labels"]]

    def items_created_after(self, kind, label, since_iso):
        since = rules.parse_ts(since_iso)
        return [v for (k, _), v in self.items.items()
                if k == kind and label in v["labels"] and rules.parse_ts(v["created_at"]) >= since]

    def notes(self, kind, iid):
        return self.note_map.get((kind, iid), [])

    def label_events(self, kind, iid):
        return self.event_map.get((kind, iid), [])

    def get_item(self, kind, iid):
        return self.items[(kind, iid)]

    def set_label(self, kind, iid, label):
        self.writes.append(("label", kind, iid, label))
        it = self.items.get((kind, iid))
        if it is not None:
            it["labels"] = [x for x in it["labels"] if not x.startswith("agent::")] + ["agent::" + label]

    def comment(self, kind, iid, body):
        self.writes.append(("comment", kind, iid, rules.agent_text(body, prefix=self.agent_prefix)))

    def edit_note(self, kind, iid, nid, body):
        self.writes.append(("edit_note", kind, iid, nid, body))

    def update_description(self, kind, iid, desc):
        self.writes.append(("description", kind, iid, desc))


def raw_issue(iid, label, created="2026-12-01T00:00:00Z", author="alice", description=""):
    return {"iid": iid, "title": "T%d" % iid, "labels": ["agent::" + label], "created_at": created,
            "description": description, "author": {"username": author}}


def note(nid, at, body, author="alice"):
    return {"id": nid, "author": {"username": author}, "created_at": at, "body": body, "system": False}


CFG = {"approvers": ["alice"], "default_branch": "main"}
T0 = rules.parse_ts("2026-12-06T14:00:00Z")  # job start
T1 = rules.parse_ts("2026-12-06T14:05:00Z")  # job end


def clock():
    return mock.patch.object(poller, "now_utc", side_effect=[T0, T1])


class TickTest(unittest.TestCase):
    def test_dry_run_makes_no_writes(self):
        gl = FakeGlab(issues=[raw_issue(1, "request")])
        action = poller.tick(CFG, gl, "alice", dry_run=True)
        self.assertEqual(action.kind, "plan")
        self.assertEqual(gl.writes, [])

    def test_execute_plan_ok(self):
        gl = FakeGlab(issues=[raw_issue(1, "request")])
        with mock.patch.object(poller, "run_job", return_value=(None, {"status": "ok"}, None)), clock():
            poller.tick(CFG, gl, "alice")
        labels = [w for w in gl.writes if w[0] == "label"]
        self.assertEqual(labels, [("label", "issue", 1, "planning"), ("label", "issue", 1, "plan-review")])

    def test_execute_implement_labels_issue_and_mr(self):
        gl = FakeGlab(issues=[raw_issue(1, "approved")],
                      mrs=[{"iid": 4, "labels": [], "description": "x", "created_at": "2026-12-06T14:03:00Z"}],
                      events={("issue", 1): [{"action": "add", "label": {"name": "agent::approved"},
                                              "user": {"username": "alice"},
                                              "created_at": "2026-12-01T00:00:00Z"}]})
        with mock.patch.object(poller, "run_job", return_value=(None, {"status": "ok", "mr_iid": 4}, None)), \
                clock():
            poller.tick(CFG, gl, "alice")
        self.assertIn(("label", "issue", 1, "in-review"), gl.writes)
        self.assertIn(("label", "mr", 4, "in-review"), gl.writes)
        desc = [w[3] for w in gl.writes if w[0] == "description" and w[1] == "mr"][0]
        self.assertTrue(desc.startswith("AGENT COMMENT"))
        self.assertTrue(desc.endswith(MARKER))

    def test_safety_net_spares_the_triggering_comment(self):
        mr_raw = {"iid": 1, "title": "MR", "labels": ["agent::in-review"], "source_branch": "agent/1-x",
                  "created_at": "2026-12-01T00:00:00Z", "description": "AGENT COMMENT\n\nx\n" + MARKER}
        gl = FakeGlab(mrs=[mr_raw], notes={("mr", 1): [note(10, "2026-12-06T13:59:55Z", "please fix")]})

        def job(cfg, action, sleep=None):
            gl.note_map[("mr", 1)].append(note(11, "2026-12-06T14:01:00Z", "agent reply without labels"))
            gl.note_map[("mr", 1)].append(note(12, "2026-12-06T14:02:00Z", "marked only\n" + MARKER))
            return None, {"status": "ok"}, None

        with mock.patch.object(poller, "run_job", side_effect=job), clock():
            poller.tick(CFG, gl, "alice")
        edits = {w[3]: w[4] for w in gl.writes if w[0] == "edit_note"}
        self.assertEqual(sorted(edits), [11, 12])
        for body in edits.values():
            self.assertTrue(body.startswith("AGENT COMMENT"))
            self.assertEqual(body.count(MARKER), 1)

    def test_implement_rerun_leaves_old_comments_on_existing_mr(self):
        """14:13 regression: an implement re-run on an issue whose MR already exists must
        not label the person's older review comment on that MR."""
        gl = FakeGlab(issues=[raw_issue(1, "approved")],
                      mrs=[{"iid": 4, "labels": ["agent::in-review"], "created_at": "2026-12-06T10:00:00Z",
                            "description": "AGENT COMMENT\n\nx\n" + MARKER}],
                      notes={("mr", 4): [note(20, "2026-12-06T13:55:38Z", "please change X")]},
                      events={("issue", 1): [{"action": "add", "label": {"name": "agent::approved"},
                                              "user": {"username": "alice"},
                                              "created_at": "2026-12-06T13:59:00Z"}]})
        with mock.patch.object(poller, "run_job", return_value=(None, {"status": "ok", "mr_iid": 4}, None)), \
                clock():
            poller.tick(CFG, gl, "alice")
        self.assertEqual([w for w in gl.writes if w[0] in ("edit_note", "description")], [])

    def test_followup_issue_gets_labelled(self):
        gl = FakeGlab(issues=[raw_issue(1, "approved"),
                              raw_issue(9, "proposed", created="2026-12-06T14:02:00Z", description="Found it"),
                              raw_issue(8, "proposed", created="2026-12-06T09:00:00Z", description="old")],
                      events={("issue", 1): [{"action": "add", "label": {"name": "agent::approved"},
                                              "user": {"username": "alice"},
                                              "created_at": "2026-12-06T13:59:00Z"}]})
        gl.items[("mr", 4)] = {"iid": 4, "labels": [], "created_at": "2026-12-06T14:03:00Z",
                               "description": "AGENT COMMENT\n\nx\n" + MARKER}
        with mock.patch.object(poller, "run_job", return_value=(None, {"status": "ok", "mr_iid": 4}, None)), \
                clock():
            poller.tick(CFG, gl, "alice")
        fixed = [w[2] for w in gl.writes if w[0] == "description" and w[1] == "issue"]
        self.assertEqual(fixed, [9])

    def test_failure_comment_explains(self):
        gl = FakeGlab(issues=[raw_issue(2, "approved")],
                      events={("issue", 2): [{"action": "add", "label": {"name": "agent::approved"},
                                              "user": {"username": "alice"},
                                              "created_at": "2026-12-01T00:00:00Z"}]})
        facts = {"reason": "stopped_early", "nudges": 3, "steps": ["Skill security-review"],
                 "last_message": "# Security review: no vulnerabilities found", "denied": [],
                 "unpushed": {"branch": "agent/2-x", "commits": ["b3d9737 Validate names"], "dirty": False,
                              "branch_on_origin": False},
                 "job_dir": "/w/jobs/j", "num_turns": 28, "cost_usd": 0.32, "duration_s": 77}
        with mock.patch.object(poller, "run_job",
                               return_value=(None, {"status": "failed", "summary": "x"}, facts)), clock():
            poller.tick(CFG, gl, "alice")
        self.assertIn(("label", "issue", 2, "blocked"), gl.writes)
        comment = [w for w in gl.writes if w[0] == "comment"][0][3]
        self.assertTrue(comment.startswith("AGENT COMMENT"))
        self.assertIn("ended its session before finishing", comment)
        self.assertIn("Skill security-review", comment)
        self.assertIn("b3d9737", comment)
        self.assertIn("Set `agent::approved` to retry the build", comment)

    def test_poller_exception_blocks_with_comment(self):
        gl = FakeGlab(issues=[raw_issue(1, "request")])
        with mock.patch.object(poller, "run_job", side_effect=RuntimeError("boom")), clock():
            poller.tick(CFG, gl, "alice")
        self.assertIn(("label", "issue", 1, "blocked"), gl.writes)
        comment = [w for w in gl.writes if w[0] == "comment"][0][3]
        self.assertIn("boom", comment)
        self.assertIn("Set `agent::request` to plan again", comment)

    def test_revert_non_approver(self):
        gl = FakeGlab(issues=[raw_issue(1, "approved")],
                      events={("issue", 1): [{"action": "add", "label": {"name": "agent::approved"},
                                              "user": {"username": "stranger"},
                                              "created_at": "2026-12-01T00:00:00Z"}]})
        poller.tick(CFG, gl, "alice")
        self.assertIn(("label", "issue", 1, "plan-review"), gl.writes)

    def test_startup_reads_registry(self):
        gl = FakeGlab()
        gl.current_user = lambda: {"username": "alice"}
        gl.user_exists = lambda name: True
        gl.project_info = lambda: {"container_registry_image_prefix": "registry.example/g/p",
                                   "container_registry_access_level": "enabled"}
        cfg = dict(CFG, docker={"context": "default"})
        poller.startup(cfg, gl)
        self.assertEqual((cfg["_user"], cfg["_registry"], cfg["_registry_image"]),
                         ("alice", "registry.example", "registry.example/g/p"))
        gl.project_info = lambda: {"container_registry_image_prefix": "registry.example/g/p",
                                   "container_registry_access_level": "disabled"}
        cfg = dict(CFG, docker={"context": "default"})
        poller.startup(cfg, gl)
        self.assertNotIn("_registry", cfg)

    def test_startup_recovery(self):
        gl = FakeGlab(issues=[raw_issue(1, "implementing"), raw_issue(2, "planning")])
        gl.current_user = lambda: {"username": "alice"}
        gl.user_exists = lambda name: True
        poller.startup(CFG, gl)
        self.assertIn(("label", "issue", 1, "approved"), gl.writes)
        self.assertIn(("label", "issue", 2, "request"), gl.writes)


class InstallHomeTest(unittest.TestCase):
    def test_merges_settings(self):
        dest = Path(tempfile.mkdtemp())
        (dest / "settings.json").write_text(json.dumps(
            {"env": {"ANTHROPIC_BASE_URL": "https://llm.internal"}, "permissions": {"deny": ["Foo"]}}))
        poller.install_home(dest)
        s = json.loads((dest / "settings.json").read_text())
        self.assertEqual(s["env"]["ANTHROPIC_BASE_URL"], "https://llm.internal")
        self.assertEqual(s["env"]["DISABLE_TELEMETRY"], "1")
        self.assertEqual(set(s["permissions"]["deny"]), {"Foo", "WebFetch", "WebSearch"})
        self.assertTrue((dest / "skills" / "plan-issue" / "SKILL.md").exists())
        self.assertTrue((dest / "agents" / "reviewer.md").exists())
        self.assertTrue((dest / "hooks" / "require-outcome.py").exists())
        self.assertEqual(len(s["hooks"]["Stop"]), 1)
        # Re-installing doesn't duplicate our hook, and keeps someone else's.
        s["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "other"}]})
        (dest / "settings.json").write_text(json.dumps(s))
        poller.install_home(dest)
        s = json.loads((dest / "settings.json").read_text())
        cmds = [h["command"] for e in s["hooks"]["Stop"] for h in e["hooks"]]
        self.assertEqual(len(cmds), 2)
        self.assertIn("other", cmds)


class StdlibOnlyTest(unittest.TestCase):
    STDLIB_39 = {"argparse", "json", "os", "re", "shutil", "signal", "string", "subprocess", "sys",
                 "time", "datetime", "pathlib", "collections", "urllib"}

    def test_agent_imports_only_stdlib(self):
        stdlib = getattr(sys, "stdlib_module_names", self.STDLIB_39)
        for path in list((ROOT / "agent").glob("*.py")) + [ROOT / "claude-home" / "hooks" / "require-outcome.py"]:
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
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
        for path in list((ROOT / "agent").glob("*.py")) + [ROOT / "claude-home" / "hooks" / "require-outcome.py"]:
            ast.parse(path.read_text(), feature_version=(3, 9))


if __name__ == "__main__":
    unittest.main()


SEP_CFG = {"approvers": ["alice"], "default_branch": "main", "gitlab_url": "https://gitlab.example",
           "_user": "agent-bot", "_identity": "separate"}


def startup_glab(user_info, **kw):
    gl = FakeGlab(**kw)
    gl.current_user = lambda: user_info
    gl.user_exists = lambda name: True
    return gl


class IdentityTest(unittest.TestCase):
    def test_auto_resolves_by_approvers(self):
        cfg = dict(CFG, identity="auto")
        gl = startup_glab({"username": "alice"})
        poller.startup(cfg, gl)
        self.assertEqual(cfg["_identity"], "shared")
        self.assertTrue(gl.agent_prefix)
        cfg = dict(CFG, identity="auto")
        gl = startup_glab({"username": "agent-bot"})
        poller.startup(cfg, gl)
        self.assertEqual((cfg["_identity"], cfg["_user"]), ("separate", "agent-bot"))
        self.assertFalse(gl.agent_prefix)

    def test_forced_modes(self):
        cfg = dict(CFG, identity="separate")
        with self.assertRaises(SystemExit):
            poller.startup(cfg, startup_glab({"username": "alice"}))
        cfg = dict(CFG, identity="shared")
        poller.startup(cfg, startup_glab({"username": "agent-bot"}))
        self.assertEqual(cfg["_identity"], "shared")
        with self.assertRaises(SystemExit):
            poller.startup(dict(CFG, identity="bot"), startup_glab({"username": "agent-bot"}))

    def test_separate_recovery_keeps_approval(self):
        events = {("issue", 1): [{"action": "add", "label": {"name": "agent::approved"},
                                  "user": {"username": "alice"}, "created_at": "2026-12-01T00:00:00Z"}]}
        gl = startup_glab({"username": "agent-bot"}, issues=[raw_issue(1, "implementing")], events=events)
        cfg = dict(CFG)
        poller.startup(cfg, gl)
        self.assertIn(("label", "issue", 1, "approved"), gl.writes)
        gl.event_map[("issue", 1)].append({"action": "add", "label": {"name": "agent::approved"},
                                           "user": {"username": "agent-bot"},
                                           "created_at": "2026-12-06T00:00:00Z"})
        action = poller.tick(cfg, gl, "agent-bot", dry_run=True)
        self.assertEqual(action.kind, "implement")

    def test_separate_skips_safety_net_and_prefix(self):
        mr_raw = {"iid": 1, "title": "MR", "labels": ["agent::in-review"], "source_branch": "agent/1-x",
                  "created_at": "2026-12-01T00:00:00Z", "description": "x",
                  "author": {"username": "agent-bot"}}
        gl = FakeGlab(mrs=[mr_raw], notes={("mr", 1): [note(10, "2026-12-06T13:59:55Z", "please fix")]})
        gl.agent_prefix = False

        def job(cfg, action, sleep=None):
            gl.note_map[("mr", 1)].append(note(11, "2026-12-06T14:01:00Z", "reply", author="agent-bot"))
            return None, {"status": "failed", "summary": "nope"}, None

        with mock.patch.object(poller, "run_job", side_effect=job), clock():
            poller.tick(SEP_CFG, gl, "agent-bot")
        self.assertEqual([w for w in gl.writes if w[0] in ("edit_note", "description")], [])
        comment = [w for w in gl.writes if w[0] == "comment"][0][3]
        self.assertFalse(comment.startswith("AGENT COMMENT"))
        self.assertTrue(comment.endswith(MARKER))

    def test_identity_env(self):
        base = {"PATH": "/bin"}
        self.assertEqual(poller.identity_env(dict(SEP_CFG, _identity="shared"), base), base)
        cfg = dict(SEP_CFG, _user_info={"username": "agent-bot", "name": "Agent Bot",
                                        "email": "bot@x", "commit_email": "commit@x"})
        env = poller.identity_env(cfg, base)
        self.assertEqual((env["GIT_AUTHOR_NAME"], env["GIT_AUTHOR_EMAIL"], env["GIT_COMMITTER_EMAIL"]),
                         ("Agent Bot", "commit@x", "commit@x"))
        env = poller.identity_env(dict(SEP_CFG, _user_info={"username": "agent-bot"}), base)
        self.assertEqual((env["GIT_AUTHOR_NAME"], env["GIT_AUTHOR_EMAIL"]),
                         ("agent-bot", "agent-bot@noreply.gitlab.example"))

    def test_system_prompt_per_mode(self):
        item = {"iid": 1}
        shared = poller.render_system(poller.template_values(dict(SEP_CFG, _identity="shared", project_path="g/p",
            branch_prefix="agent/", test_command="t", max_new_issues_per_job=3), item, "plan", "/j", None))
        self.assertIn("same GitLab user as the approvers", shared)
        self.assertIn("**first line** is exactly `AGENT COMMENT`", shared)
        sep = poller.render_system(poller.template_values(dict(SEP_CFG, project_path="g/p",
            branch_prefix="agent/", test_command="t", max_new_issues_per_job=3), item, "plan", "/j", None))
        self.assertIn("You post as GitLab user `agent-bot`", sep)
        self.assertNotIn("**first line**", sep)
        self.assertIn(MARKER, sep)
        self.assertNotIn("{{", sep)


class SplitTest(unittest.TestCase):
    def test_split_labels_parent_and_children_get_safety_net(self):
        approved = [{"action": "add", "label": {"name": "agent::approved"}, "user": {"username": "alice"},
                     "created_at": "2026-12-06T13:59:00Z"}]
        gl = FakeGlab(issues=[raw_issue(1, "approved"),
                              raw_issue(11, "proposed", created="2026-12-06T14:02:00Z", description="Split from #1.")],
                      events={("issue", 1): approved})
        outcome = {"status": "split", "summary": "two parts", "issues": [11]}
        with mock.patch.object(poller, "run_job", return_value=(None, outcome, None)), clock():
            poller.tick(dict(CFG), gl, "alice")
        self.assertIn(("label", "issue", 1, "split"), gl.writes)
        self.assertEqual([w for w in gl.writes if w[0] == "label" and w[1] == "mr"], [])
        comment = [w for w in gl.writes if w[0] == "comment"][0][3]
        self.assertIn("#11", comment)
        fixed = [w[2] for w in gl.writes if w[0] == "description" and w[1] == "issue"]
        self.assertEqual(fixed, [11])

    def test_split_label_is_set_up(self):
        self.assertIn("split", poller.LABEL_COLORS)
        self.assertEqual(set(poller.LABEL_COLORS), set(rules.AGENT_LABELS))

    def test_split_cap_in_system_prompt(self):
        cfg = dict(CFG, project_path="g/p", branch_prefix="agent/", test_command="t",
                   max_new_issues_per_job=3, max_split_issues=4)
        system = poller.render_system(poller.template_values(cfg, {"iid": 1}, "plan", "/j", None))
        self.assertIn("at most 4 child issues", system)
        self.assertIn("link_type=relates_to", system)

