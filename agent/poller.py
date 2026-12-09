"""The poller: one process per project. Reads the agent's GitLab To-Do list and the
conversations it's part of, runs a job per request (a few at once, one per issue or MR),
and makes sure every request gets an answer in its thread.

    python3 -m agent.poller --config ~/.config/gitlab-agent/<project>.json [--once] [--dry-run]
    python3 -m agent.poller install-home
"""
import argparse
import json
import os
import re
import shlex
import shutil
import signal
import string
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent import context, diagnose, rules
from agent.glab import Glab, GlabError, glab_env

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CLAUDE_HOME = "~/.config/gitlab-agent/claude"

DEFAULTS = {
    "ca_bundle": None,
    "branch_prefix": "agent/",
    "poll_interval_seconds": 60,
    "scoped_test_hint": "",
    "allowed_test_commands": [],
    "allowed_commands": [],
    "docker": None,
    "docker_bin": "docker",
    "simplify": True,
    "claude_bin": "claude",
    "glab_bin": "glab",
    "claude_config_dir": DEFAULT_CLAUDE_HOME,
    "model": None,
    "reviewer_model": None,
    "max_turns": {"read": 60, "write": 200},
    "timeout_minutes": {"read": 30, "write": 120},
    "rate_limit_cooldown_seconds": 180,
    "rate_limit_max_tries": 5,
    "max_stop_nudges": 3,
    "max_new_issues_per_job": 3,
    "max_split_issues": 5,
    "agent_username": None,
    "min_access_level": 30,
    "max_concurrent_jobs": 3,
    "max_jobs_per_item_per_hour": 6,
    "todo_actions": list(rules.DEFAULT_TODO_ACTIONS),
    "ignore_users": [],
    "reply_to_unauthorized": True,
    "followup_labels": [],
    "plan_first": "judgement",
    "scan_slack_seconds": 120,
}
REQUIRED = ["gitlab_url", "project_id", "project_path", "default_branch", "work_dir", "test_command"]
OBSOLETE = ["approvers", "identity"]
PLAN_FIRST = ("judgement", "always")
ROLES = {10: "Guest", 15: "Planner", 20: "Reporter", 30: "Developer", 40: "Maintainer", 50: "Owner"}
REVIEWER_MODEL_ENV = "GITLAB_AGENT_REVIEWER_MODEL"

READ_TOOLS = ["Read", "Glob", "Grep", "Bash(glab *)", "Bash(git log *)", "Bash(git show *)",
              "Bash(git grep *)", "Bash(git diff *)", "Bash(git status *)", "Bash(git blame *)",
              "Bash(git fetch *)", "Bash(cat *)"]
# NOTE FOR NETWORK AGENT: check the rule syntax (Bash(git *) or Bash(git:*)) and the
# subagent tool name (Agent or Task) on the pinned Claude Code version.
WRITE_TOOLS = ["Edit", "Write", "Bash(git *)", "Agent", "Skill"]
DOCKER_WRITE_TOOLS = ["Bash(docker *)"]
# Read-only jobs may only look at what Docker has.
DOCKER_READ_TOOLS = ["Bash(docker version*)", "Bash(docker info*)", "Bash(docker images*)",
                     "Bash(docker image ls*)", "Bash(docker image inspect *)", "Bash(docker buildx version*)"]
# NOTE FOR NETWORK AGENT: check that --disallowedTools takes these rules and that they win
# over the Bash(glab *) allow rule on the pinned Claude Code version.
DENY_TOOLS = ["Bash(glab mr merge*)", "Bash(glab mr approve*)", "Bash(glab * delete*)"]

_LOG_LOCK = threading.Lock()
STOPPING = threading.Event()


# -- small helpers --------------------------------------------------------------

def log(event, **fields):
    rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event}
    rec.update(fields)
    with _LOG_LOCK:
        print(json.dumps(rec, default=str), flush=True)


def now_utc():
    return datetime.now(timezone.utc)


def load_config(path):
    with open(os.path.expanduser(path)) as f:
        cfg = json.load(f)
    missing = [k for k in REQUIRED if k not in cfg]
    if missing:
        raise SystemExit("config %s is missing: %s" % (path, ", ".join(missing)))
    old = [k for k in OBSOLETE if k in cfg]
    if old:
        log("config_obsolete", keys=old, note="ignored: anyone with min_access_level directs the agent")
    merged = dict(DEFAULTS)
    merged.update(cfg)
    for key in ("max_turns", "timeout_minutes"):
        d = dict(DEFAULTS[key])
        d.update(cfg.get(key) or {})
        merged[key] = d
    for key in ("work_dir", "ca_bundle", "claude_config_dir"):
        if merged.get(key):
            merged[key] = os.path.expanduser(merged[key])
    if merged["plan_first"] not in PLAN_FIRST:
        raise SystemExit("plan_first must be one of %s, not %r" % (", ".join(PLAN_FIRST), merged["plan_first"]))
    return merged


def role_name(level):
    return ROLES.get(level, "access level %s" % level)


def branch_name(cfg, iid, title):
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40].rstrip("-") or "issue"
    return "%s%s-%s" % (cfg["branch_prefix"], iid, slug)


def repo_url(cfg):
    return "%s/%s.git" % (cfg["gitlab_url"].rstrip("/"), cfg["project_path"])


def git_env(cfg, base):
    """Credential helper for the agent's runs only, via GIT_CONFIG_* env vars (git 2.31+).
    The empty first value resets any helpers from the user's own git config."""
    env = dict(base)
    key = "credential.%s.helper" % cfg["gitlab_url"].rstrip("/")
    env.update({
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": key, "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": key, "GIT_CONFIG_VALUE_1": "!%s auth git-credential" % cfg["glab_bin"],
        "GIT_TERMINAL_PROMPT": "0",
    })
    return env


def identity_env(cfg, base):
    """Commits are authored by the agent's GitLab account, not the Linux user's git identity."""
    env = dict(base)
    info = cfg.get("_user_info") or {}
    user = info.get("username") or cfg.get("_user")
    if not user:
        return env
    host = re.sub(r"^https?://", "", cfg["gitlab_url"]).split("/")[0]
    name = info.get("name") or user
    email = (info.get("commit_email") or info.get("email") or info.get("public_email")
             or "%s@noreply.%s" % (user, host))
    env.update({"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
                "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email})
    return env


def allowed_tools(mode, cfg, job_dir):
    tools = list(READ_TOOLS)
    # Every job may write files in the job dir (outcome.json, comment drafts); read-only jobs
    # only directly in it, so not in the clone (job_dir/repo).
    # File-path rules are Edit(...) rules; they cover Write too. "//" = absolute path.
    tools.append(("Edit(/%s/**)" if mode == "write" else "Edit(/%s/*)") % str(job_dir))
    docker = bool(cfg.get("docker"))
    if mode == "write":
        tools += WRITE_TOOLS
        if docker:
            tools += DOCKER_WRITE_TOOLS
        for cmd in ([cfg["test_command"]] + list(cfg.get("allowed_test_commands") or [])
                    + list(cfg.get("allowed_commands") or [])):
            tools.append("Bash(%s)" % cmd)
    elif docker:
        tools += DOCKER_READ_TOOLS
    seen, out = set(), []
    for t in tools:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def docker_notes(cfg):
    """The Docker section of CLAUDE.md, or "" when Docker is off for the project."""
    if not cfg.get("docker"):
        return ""
    lines = ["- Docker is available (the host's system daemon) in full jobs. Use `docker run --rm`, "
             "and remove any container you start."]
    if cfg.get("_registry_image"):
        lines.append(
            "- The project's container registry is %s, and you are already logged in to it. "
            "This project's images are `%s` or `%s/<name>`, with a tag. Push only there."
            % (cfg["_registry"], cfg["_registry_image"], cfg["_registry_image"]))
    return "\n".join(lines) + "\n"


def reviewer_model(cfg, env):
    """Model for the second-opinion reviewer subagent: config wins, then the env var; None = off."""
    return cfg.get("reviewer_model") or env.get(REVIEWER_MODEL_ENV) or None


def reviewer_agent(model, home_src=None):
    """The `reviewer` subagent for --agents, from claude-home/agents/reviewer.md, pinned to model."""
    src = Path(home_src or REPO_ROOT / "claude-home") / "agents" / "reviewer.md"
    _, front, body = src.read_text().split("---\n", 2)
    meta = dict(line.split(":", 1) for line in front.splitlines() if ":" in line)
    meta = {k.strip(): v.strip() for k, v in meta.items()}
    return {
        "description": meta["description"],
        "tools": [t.strip() for t in meta["tools"].split(",") if t.strip()],
        "prompt": body.strip(),
        "model": model,
    }


def plan_first_text(cfg):
    if cfg.get("plan_first") == "always":
        return ("Before changing code for any new piece of work, post a plan and wait for a "
                "developer other than you to approve it. Small fixes a developer asks for on an "
                "existing MR don't need a plan.")
    return ("Issue assignments always get a plan first. For mentions, use judgement like a senior "
            "developer: do small, clear requests directly; post a plan and wait for approval when "
            "the work is large (Size L), ambiguous, risky, or changes behaviour people rely on.")


def template_values(cfg, unit, job_dir, branch, reviewer=None):
    kind, iid = unit["target"]
    labels = cfg.get("followup_labels") or []
    return {
        "AGENT_USER": cfg.get("_user") or "",
        "MIN_ROLE": role_name(cfg["min_access_level"]),
        "PLAN_FIRST": plan_first_text(cfg),
        "FOLLOWUP_LABEL_ARGS": "".join(" --label %s" % shlex.quote(lab) for lab in labels),
        "DOCKER_NOTES": docker_notes(cfg),
        "REGISTRY": cfg.get("_registry") or "",
        "REGISTRY_IMAGE": cfg.get("_registry_image") or "",
        "PROJECT_PATH": cfg["project_path"],
        "BRANCH_PREFIX": cfg["branch_prefix"],
        "DEFAULT_BRANCH": cfg["default_branch"],
        "TEST_COMMAND": cfg["test_command"],
        "SCOPED_TEST_HINT": cfg.get("scoped_test_hint") or "",
        "SIMPLIFY": "on" if cfg.get("simplify") else "off",
        "REVIEWER": "on (model %s)" % reviewer if reviewer else "off",
        "MAX_NEW_ISSUES": str(cfg["max_new_issues_per_job"]),
        "MAX_SPLIT_ISSUES": str(cfg["max_split_issues"]),
        "MARKER": rules.MARKER,
        "JOB_DIR": str(job_dir),
        "OUTCOME": str(Path(job_dir) / "outcome.json"),
        "REQUEST": str(Path(job_dir) / "request.md"),
        "TARGET": rules.target_ref(unit["target"]),
        "IID": str(iid),
        "MODE": unit["mode"],
        "BRANCH": branch or "",
    }


def render_braces(text, values):
    """{{KEY}} templates (CLAUDE.md)."""
    return re.sub(r"\{\{([A-Z_]+)\}\}", lambda m: values.get(m.group(1), m.group(0)), text)


def render_prompt(name, values, prompts_dir=None):
    prompts_dir = Path(prompts_dir or REPO_ROOT / "prompts")
    text = (prompts_dir / ("%s.md" % name)).read_text()
    return string.Template(text).safe_substitute(values)


def render_system(values, home_src=None):
    src = Path(home_src or REPO_ROOT / "claude-home") / "CLAUDE.md.tmpl"
    return render_braces(src.read_text(), values)


# -- running claude ----------------------------------------------------------

RATE_RE = re.compile(r"rate.?limit|\b429\b|overloaded", re.I)
_ACTIVE = set()
_ACTIVE_LOCK = threading.Lock()


def claude_argv(cfg, mode, job_dir, system_prompt, resume=None, reviewer=None):
    prompt = "Continue the job." if resume else "Read and follow %s" % (Path(job_dir) / "prompt.md")
    argv = [cfg["claude_bin"], "-p", prompt,
            "--output-format", "json",
            "--max-turns", str(cfg["max_turns"].get(mode, 100)),
            "--permission-mode", "acceptEdits" if mode == "write" else "default",
            "--allowedTools", ",".join(allowed_tools(mode, cfg, job_dir)),
            "--disallowedTools", ",".join(DENY_TOOLS),
            "--add-dir", str(job_dir),
            "--append-system-prompt", system_prompt]
    if cfg.get("model"):
        argv += ["--model", cfg["model"]]
    if reviewer and mode == "write":
        # Overrides the same-named agent file in CLAUDE_CONFIG_DIR/agents for this session only.
        argv += ["--agents", json.dumps({"reviewer": reviewer_agent(reviewer)})]
    if resume:
        argv += ["--resume", resume]
    return argv


def kill_active():
    """Stop every running claude process group (on shutdown)."""
    with _ACTIVE_LOCK:
        pids = list(_ACTIVE)
    for pid in pids:
        try:
            os.killpg(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass


def run_process(argv, cwd, env, timeout):
    """Run in its own process group; kill the whole group on timeout.
    Returns (returncode or None on timeout, stdout, stderr)."""
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True)
    with _ACTIVE_LOCK:
        _ACTIVE.add(proc.pid)
    try:
        try:
            out, err = proc.communicate(timeout=timeout)
            return proc.returncode, out, err
        except subprocess.TimeoutExpired:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(proc.pid, sig)
                except ProcessLookupError:
                    break
                try:
                    out, err = proc.communicate(timeout=10)
                    return None, out, err
                except subprocess.TimeoutExpired:
                    continue
            out, err = proc.communicate()
            return None, out, err
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE.discard(proc.pid)


def parse_claude_output(stdout):
    try:
        data = json.loads(stdout)
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def is_rate_limited(returncode, result, stdout, stderr):
    if returncode == 0 and not result.get("is_error"):
        return False
    # Claude Code 2.1.x reports api_error / api_error_status on failed runs.
    # NOTE FOR NETWORK AGENT: confirm these fields on the pinned version.
    if result.get("api_error_status") == 429:
        return True
    text = " ".join([str(result.get("result") or ""), str(result.get("subtype") or ""),
                     str(result.get("api_error") or ""),
                     stderr or "", "" if result else (stdout or "")])
    return bool(RATE_RE.search(text))


def run_claude(cfg, mode, job_dir, env, system_prompt, sleep=time.sleep, reviewer=None):
    """Run the worker, resuming after rate limits. Returns (status, last result dict);
    status is 'done', 'timeout', 'rate_limited' or 'stopped' (poller shutting down)."""
    job_dir = Path(job_dir)
    timeout = cfg["timeout_minutes"].get(mode, 60) * 60
    deadline = time.monotonic() + timeout
    session = None
    result = {}
    tries = cfg.get("rate_limit_max_tries", 5)
    for attempt in range(1, tries + 1):
        if STOPPING.is_set():  # shutdown already killed the running claudes: start no more
            return "stopped", result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "timeout", result
        argv = claude_argv(cfg, mode, job_dir, system_prompt, resume=session, reviewer=reviewer)
        rc, out, err = run_process(argv, cwd=str(job_dir / "repo"), env=env, timeout=remaining)
        (job_dir / "claude.json").write_text(out or "")
        if attempt > 1:
            (job_dir / ("claude-%d.json" % attempt)).write_text(out or "")
        if err:
            with open(job_dir / "claude.stderr", "a") as f:
                f.write(err)
        result = parse_claude_output(out)
        log("claude_run", job=job_dir.name, attempt=attempt, returncode=rc,
            subtype=result.get("subtype"), is_error=result.get("is_error"),
            num_turns=result.get("num_turns"), cost_usd=result.get("total_cost_usd"),
            session_id=result.get("session_id"))
        if STOPPING.is_set():
            return "stopped", result
        if rc is None:
            return "timeout", result
        if not is_rate_limited(rc, result, out, err):
            return "done", result
        session = result.get("session_id") or session
        if attempt < tries:
            log("rate_limited", job=job_dir.name, attempt=attempt,
                cooldown=cfg["rate_limit_cooldown_seconds"])
            sleep(cfg["rate_limit_cooldown_seconds"])
    return "rate_limited", result


# -- jobs ---------------------------------------------------------------------

def setup_docker(cfg, job_dir, env):
    """Point the agent's docker CLI at the configured context and log in to the project's
    registry with the job's token, using a Docker config dir inside the job dir (removed by
    cleanup_docker). Changes env in place. Returns an error message, or None."""
    docker = cfg.get("docker")
    if not docker:
        return None
    if docker.get("context"):
        env["DOCKER_CONTEXT"] = docker["context"]
    if not docker.get("login", True) or not cfg.get("_registry"):
        return None
    config_dir = Path(job_dir) / ".docker"
    config_dir.mkdir(mode=0o700, exist_ok=True)
    env["DOCKER_CONFIG"] = str(config_dir)
    argv = [cfg["docker_bin"], "login", cfg["_registry"], "-u", cfg.get("_user") or "oauth2",
            "--password-stdin"]
    try:
        p = subprocess.run(argv, input=env.get("GITLAB_TOKEN", ""), env=env, capture_output=True,
                           text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        return "docker login %s: %s" % (cfg["_registry"], e)
    if p.returncode != 0:
        return "docker login %s: %s" % (cfg["_registry"], (p.stderr or p.stdout).strip()[-500:])
    return None


def cleanup_docker(job_dir):
    """The job's Docker config holds the registry token: never leave it behind."""
    shutil.rmtree(Path(job_dir) / ".docker", ignore_errors=True)


def new_job_dir(cfg, target):
    stamp = now_utc().strftime("%Y%m%d-%H%M%S")
    base = Path(cfg["work_dir"]) / "jobs" / ("%s-%s-%s" % (stamp, target[0], target[1]))
    path, n = base, 1
    while path.exists():
        n += 1
        path = base.with_name("%s.%d" % (base.name, n))
    path.mkdir(parents=True)
    return path


def job_branches(cfg, unit):
    """(branch the agent works on, branch to clone)."""
    item = unit["item"]
    kind, iid = unit["target"]
    if kind == "mr":
        branch = item.get("source_branch")
        return branch, (cfg["default_branch"] if item["is_fork"] or not branch else branch)
    return branch_name(cfg, iid, item["title"]), cfg["default_branch"]


def clone(cfg, env, branch, dest):
    return subprocess.run(["git", "clone", "--quiet", "--branch", branch, repo_url(cfg), str(dest)],
                          env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)


def run_job(cfg, unit, base_env=None, sleep=time.sleep):
    """Clone, render, run claude, read the outcome. Never raises for job failures.
    Returns (job_dir, outcome, facts); facts is None on success, else a diagnose.collect()
    dict explaining the failure."""
    mode = unit["mode"]
    started = time.monotonic()
    job_dir = new_job_dir(cfg, unit["target"])

    def fail(reason, detail=None, result=None, summary=None):
        facts = diagnose.collect(cfg, job_dir, reason, result=result, detail=detail,
                                 duration_s=time.monotonic() - started)
        return job_dir, {"status": "failed", "summary": summary or detail or reason}, facts

    branch, clone_branch = job_branches(cfg, unit)
    (job_dir / "job.json").write_text(json.dumps({
        "kind": unit["target"][0], "iid": unit["target"][1], "mode": mode, "branch": branch,
        "triggers": [t["type"] for t in unit["triggers"]],
        "todo_ids": unit["todo_ids"],
        "outcome": str(job_dir / "outcome.json"),
        "max_stop_nudges": cfg["max_stop_nudges"],
        "max_turns": cfg["max_turns"].get(mode), "timeout_minutes": cfg["timeout_minutes"].get(mode),
    }, indent=2))

    env = glab_env(cfg, base_env)
    env = git_env(cfg, env)
    env = identity_env(cfg, env)
    env["CLAUDE_CONFIG_DIR"] = cfg["claude_config_dir"]
    env["AGENT_JOB_DIR"] = str(job_dir)
    if not env.get("GITLAB_TOKEN"):
        return fail("poller_error", "GITLAB_TOKEN is not set for the poller.")

    cloned = clone(cfg, env, clone_branch, job_dir / "repo")
    if cloned.returncode != 0 and clone_branch != cfg["default_branch"]:
        # e.g. the MR is merged and its branch deleted: answer from the default branch.
        log("clone_fallback", branch=clone_branch, error=cloned.stderr.strip()[-200:])
        shutil.rmtree(job_dir / "repo", ignore_errors=True)
        cloned = clone(cfg, env, cfg["default_branch"], job_dir / "repo")
    if cloned.returncode != 0:
        return fail("clone_failed", cloned.stderr.strip()[-500:])

    docker_error = setup_docker(cfg, job_dir, env) if mode == "write" else None
    try:
        if docker_error:
            return fail("registry_login_failed", docker_error)
        reviewer = reviewer_model(cfg, env) if mode == "write" else None
        values = template_values(cfg, unit, job_dir, branch, reviewer=reviewer)
        (job_dir / "request.md").write_text(context.render_request(unit, cfg.get("_user"), job_dir))
        (job_dir / "prompt.md").write_text(render_prompt("respond", values))
        system_prompt = render_system(values)
        status, result = run_claude(cfg, mode, job_dir, env, system_prompt, sleep=sleep,
                                    reviewer=reviewer)
        if status != "done":  # stopped, timeout or rate_limited
            return fail(status, result=result)
        outcome, error = diagnose.read_outcome(job_dir)
        if outcome is None:
            if error:
                return fail("invalid_outcome", error, result)
            if result.get("subtype") == "error_max_turns":
                return fail("max_turns", result=result)
            if result.get("is_error") and result.get("api_error"):
                return fail("api_error", str(result.get("api_error")), result)
            return fail("stopped_early", result=result)
        if outcome["status"] == "failed":
            facts = diagnose.collect(cfg, job_dir, "agent_failed", result=result,
                                     detail=outcome.get("summary"), duration_s=time.monotonic() - started)
            return job_dir, outcome, facts
        return job_dir, outcome, None
    finally:
        cleanup_docker(job_dir)


# -- state ----------------------------------------------------------------------

class StateStore:
    """Watermarks in work_dir/state.json. GitLab is the source of truth; losing this file
    only means the poller starts watching from now (pending To-Do items still run).

    watch_since: when watching started (default handled time for items never handled);
    scan_since: the last conversation scan; handled: per target, the newest request time a
    job consumed; pending: targets to look at again (deferred, or finished while new
    comments may have arrived)."""

    def __init__(self, path, now):
        self.path = Path(path)
        self.lock = threading.Lock()
        data = {}
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text())
            except ValueError as e:
                log("state_unreadable", path=str(self.path), error=str(e))
            if not isinstance(data, dict):
                log("state_unreadable", path=str(self.path), error="not a JSON object")
                data = {}
        start = rules.iso(now)
        self.data = {
            "version": 1,
            "watch_since": data.get("watch_since") or start,
            "scan_since": data.get("scan_since") or start,
            "handled": dict(data.get("handled") or {}),
            "pending": sorted(set(data.get("pending") or [])),
        }

    def handled(self, target):
        """The target's own handled watermark, or None if no job ever handled it."""
        with self.lock:
            return self.data["handled"].get(rules.target_key(target))

    def handled_since(self, target):
        """The target's handled watermark, defaulting to when watching started."""
        with self.lock:
            return self._handled_since(rules.target_key(target))

    def _handled_since(self, key):
        return self.data["handled"].get(key) or self.data["watch_since"]

    def consume(self, target, triggers):
        with self.lock:
            key = rules.target_key(target)
            self.data["handled"][key] = rules.handled_until(triggers, self._handled_since(key))

    @property
    def scan_since(self):
        return self.data["scan_since"]

    def set_scan_since(self, when):
        with self.lock:
            self.data["scan_since"] = rules.iso(when)

    def pending_targets(self):
        with self.lock:
            return [rules.parse_target_key(key) for key in self.data["pending"]]

    def add_pending(self, target):
        with self.lock:
            key = rules.target_key(target)
            if key not in self.data["pending"]:
                self.data["pending"] = sorted(self.data["pending"] + [key])

    def discard_pending(self, target):
        with self.lock:
            key = rules.target_key(target)
            self.data["pending"] = [k for k in self.data["pending"] if k != key]

    def save(self):
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True))
            os.replace(str(tmp), str(self.path))


class Directors:
    """Who may direct the agent: project members at or above min_access_level (the agent
    itself and ignore_users are excluded by the rules). Access levels are cached for ttl
    seconds."""

    def __init__(self, gl, cfg, ttl=600, clock=time.monotonic):
        self.gl = gl
        self.cfg = cfg
        self.ttl = ttl
        self.clock = clock
        self.lock = threading.Lock()
        self.levels = {}
        self.ids = {}

    def level(self, username, user_id=None):
        with self.lock:
            hit = self.levels.get(username)
            if hit and self.clock() - hit[1] < self.ttl:
                return hit[0]
        if user_id is None:
            with self.lock:
                user_id = self.ids.get(username)
            if user_id is None:
                user_id = self.gl.user_id(username)
                with self.lock:
                    self.ids[username] = user_id
        level = self.gl.access_level(user_id) if user_id is not None else 0
        with self.lock:
            self.levels[username] = (level, self.clock())
        return level

    def __call__(self, username, user_id=None):
        return bool(username) and self.level(username, user_id) >= self.cfg["min_access_level"]


# -- one tick: find the work ---------------------------------------------------

def gather(cfg, gl, state, directors, busy=(), seen=None):
    """Read GitLab: (units, refusals, ignored_todo_ids).

    units: one per target with requests (rules.make_unit); refusals: triggers from people
    who may not direct the agent; ignored: To-Do items to mark done without acting.
    busy: targets not to examine now (running, or over their hourly cap); they stay pending.
    seen: target -> updated_at when last examined; a listed item that hasn't changed since,
    and has no To-Do item and isn't pending, is skipped (updated in place)."""
    seen = {} if seen is None else seen
    actions = set(cfg["todo_actions"])
    todos_by_target, ignored = {}, []
    for raw in gl.todos():
        todo = rules.normalize_todo(raw)
        if todo["action"] not in actions or todo["kind"] is None:
            ignored.append(todo["id"])
        else:
            todos_by_target.setdefault((todo["kind"], todo["iid"]), []).append(todo)

    since = rules.parse_ts(state.scan_since) - timedelta(seconds=cfg["scan_slack_seconds"])
    listed = {}
    for kind in ("issue", "mr"):
        for raw in gl.list_updated(kind, rules.iso(since)):
            listed[(kind, raw["iid"])] = raw

    pending = set(state.pending_targets())
    units, refusals = [], []
    for target in sorted(set(todos_by_target) | set(listed) | pending):
        if target in busy:
            state.add_pending(target)
            continue
        raw = listed.get(target)
        if (raw and target not in todos_by_target and target not in pending
                and seen.get(target) == raw.get("updated_at")):
            continue
        try:
            unit, refused, ign = _examine(cfg, gl, state, directors, target, raw,
                                          todos_by_target.get(target, []))
        except GlabError as e:
            if e.status == 404:  # deleted, or no longer visible to the agent
                log("target_gone", target=rules.target_key(target))
                ignored += [t["id"] for t in todos_by_target.get(target, [])]
                state.discard_pending(target)
            else:
                log("target_error", target=rules.target_key(target), error=str(e))
                state.add_pending(target)
            continue
        if raw:
            seen[target] = raw.get("updated_at")
        ignored += ign
        refusals += refused
        if unit:
            units.append(unit)
        else:
            state.discard_pending(target)
    return units, refusals, ignored


def _examine(cfg, gl, state, directors, target, raw, todos):
    """One target: (unit or None, refusal triggers, ignored To-Do ids)."""
    agent, ignore = cfg["_user"], cfg["ignore_users"]
    kind, iid = target
    full = raw is None
    if full:
        raw = gl.get_item(kind, iid)
    item = rules.normalize_item(kind, raw)
    notes = rules.normalize_discussions(gl.discussions(kind, iid))
    scan = rules.scan_triggers(item, notes, agent, state.handled_since(target), directors, ignore)
    from_todos, refused, ignored = rules.todo_triggers(todos, item, notes, agent, directors, ignore,
                                                       handled=state.handled(target))
    triggers = rules.merge_triggers(from_todos, scan)
    if not triggers:
        return None, refused, ignored
    if not full and kind == "mr":
        # List responses lack diff_refs and the head pipeline.
        item = rules.normalize_item(kind, gl.get_item(kind, iid))
    return rules.make_unit(item, notes, triggers), refused, ignored


# -- answering ------------------------------------------------------------------

def post_reply(gl, target, triggers, body):
    """Answer in the requests' thread, or as a top-level comment naming the requester."""
    kind, iid = target
    discussion_id, author = rules.reply_target(triggers)
    if discussion_id:
        try:
            return gl.reply(kind, iid, discussion_id, body)
        except Exception as e:  # noqa: BLE001 - e.g. the thread was deleted
            log("reply_failed", target=rules.target_key(target), error=str(e))
    prefix = "@%s " % author if author and not rules.mentions(body, author) else ""
    return gl.comment(kind, iid, prefix + body)


def ack(gl, unit):
    """👀 on each request note (or on the item), like a person who has seen it."""
    kind, iid = unit["target"]
    on_item = False
    for t in unit["triggers"]:
        try:
            if t["note_id"] is not None:
                gl.award_emoji(kind, iid, t["note_id"])
            elif not on_item:
                gl.award_emoji(kind, iid)
                on_item = True
        except Exception as e:  # noqa: BLE001 - cosmetic
            log("ack_failed", target=rules.target_key(unit["target"]), error=str(e))


def agent_posted(cfg, gl, unit):
    """True if the agent wrote a new note on the item during the job."""
    kind, iid = unit["target"]
    known = {n["id"] for n in unit["notes"]}
    try:
        notes = rules.normalize_discussions(gl.discussions(kind, iid))
    except Exception as e:  # noqa: BLE001
        log("posted_check_failed", target=rules.target_key(unit["target"]), error=str(e))
        return False
    return any(n["id"] not in known and rules.is_agent_note(n, cfg.get("_user")) for n in notes)


def mark_done(gl, todo_ids):
    for tid in todo_ids:
        try:
            gl.mark_todo_done(tid)
        except Exception as e:  # noqa: BLE001 - it comes back next tick and is ignored then
            log("todo_done_failed", todo=tid, error=str(e))


def refuse(cfg, gl, t):
    """One polite reply to a request from someone who may not direct the agent."""
    if cfg["reply_to_unauthorized"]:
        post_reply(gl, t["target"], [t], rules.refusal_text(t["author"], role_name(cfg["min_access_level"])))
    mark_done(gl, t["todo_ids"])
    log("refused", target=rules.target_key(t["target"]), author=t["author"], type=t["type"])


def finalize(cfg, gl, state, unit, job_dir, outcome, facts):
    target = unit["target"]
    if facts is not None:
        body = diagnose.format_comment(facts, cfg.get("_user"))
        if job_dir:
            try:
                (Path(job_dir) / "diagnosis.md").write_text(body + "\n")
            except OSError:
                pass
    else:
        body = rules.fallback_reply(outcome, agent_posted(cfg, gl, unit))
    if body:
        try:
            post_reply(gl, target, unit["triggers"], body)
        except Exception as e:  # noqa: BLE001 - still record the job, or it would run again
            log("post_reply_failed", target=rules.target_key(target), error=str(e))
    mark_done(gl, unit["todo_ids"])
    state.consume(target, unit["triggers"])
    state.add_pending(target)  # look again: people may have commented while it ran
    state.save()
    log("job_end", target=rules.target_key(target), job_dir=str(job_dir), status=outcome.get("status"),
        reason=(facts or {}).get("reason"), last_step=((facts or {}).get("steps") or [None])[-1],
        mr_iid=outcome.get("mr_iid"), summary=(outcome.get("summary") or "")[:300])


def execute(cfg, gl, state, unit, sleep=time.sleep):
    """Worker thread: run one unit's job and answer."""
    target = unit["target"]
    log("job_start", target=rules.target_key(target), mode=unit["mode"],
        triggers=[t["type"] for t in unit["triggers"]], todo_ids=unit["todo_ids"])
    try:
        job_dir, outcome, facts = run_job(cfg, unit, sleep=sleep)
    except Exception as e:  # noqa: BLE001
        job_dir, outcome = None, {"status": "failed", "summary": "Poller error: %s" % e}
        facts = diagnose.collect(cfg, None, "poller_error", detail=str(e))
    if STOPPING.is_set():
        log("job_abandoned", target=rules.target_key(target), job_dir=str(job_dir))
        return  # its To-Do items and the pending target bring it back after a restart
    try:
        finalize(cfg, gl, state, unit, job_dir, outcome, facts)
    except Exception as e:  # noqa: BLE001
        log("finalize_error", target=rules.target_key(target), error=str(e))


class Scheduler:
    """Runs up to max_concurrent_jobs jobs at once, at most one per issue or MR."""

    def __init__(self, cfg, gl, state, directors, sleep=time.sleep):
        self.cfg = cfg
        self.gl = gl
        self.state = state
        self.directors = directors
        self.sleep = sleep
        self.pool = ThreadPoolExecutor(max_workers=max(1, cfg["max_concurrent_jobs"]),
                                       thread_name_prefix="job")
        self.running = {}
        self.history = {}
        self.seen = {}

    def reap(self):
        for target, fut in list(self.running.items()):
            if fut.done():
                del self.running[target]
                if fut.exception():
                    log("job_crashed", target=rules.target_key(target), error=str(fut.exception()))

    def tick(self, dry_run=False):
        self.reap()
        started = now_utc()
        capped = {t for t in self.history if rules.over_hourly_cap(
            self.history, t, started, self.cfg["max_jobs_per_item_per_hour"])}
        units, refusals, ignored = gather(self.cfg, self.gl, self.state, self.directors,
                                          set(self.running) | capped, self.seen)
        if dry_run:
            for u in units:
                log("would_run", target=rules.target_key(u["target"]), mode=u["mode"],
                    triggers=["%s by %s" % (t["type"], t["author"]) for t in u["triggers"]],
                    todo_ids=u["todo_ids"])
            for t in refusals:
                log("would_refuse", target=rules.target_key(t["target"]), author=t["author"])
            if ignored:
                log("would_ignore_todos", todo_ids=ignored)
            if not units:
                log("idle")
            return units
        mark_done(self.gl, ignored)
        for t in refusals:
            try:
                refuse(self.cfg, self.gl, t)
            except Exception as e:  # noqa: BLE001
                log("refuse_failed", target=rules.target_key(t["target"]), error=str(e))
        start, deferred = rules.plan_work(units, self.cfg["max_concurrent_jobs"] - len(self.running))
        for unit in deferred:
            self.state.add_pending(unit["target"])
            log("deferred", target=rules.target_key(unit["target"]))
        for unit in start:
            self.start(unit, started)
        self.state.set_scan_since(started)
        self.state.save()
        if not units:
            log("idle", running=len(self.running))
        return start

    def start(self, unit, now):
        target = unit["target"]
        # Pending until finalize has run: if the poller stops mid-job, a restart looks at
        # the target again (scan-only requests have no To-Do item to bring them back).
        self.state.add_pending(target)
        ack(self.gl, unit)
        self.history.setdefault(target, []).append(rules.iso(now))
        self.history[target] = self.history[target][-20:]
        self.running[target] = self.pool.submit(execute, self.cfg, self.gl, self.state, unit, self.sleep)

    def wait(self):
        for fut in list(self.running.values()):
            fut.result()
        self.reap()

    def shutdown(self):
        STOPPING.set()
        kill_active()
        self.pool.shutdown(wait=True)


# -- poller ---------------------------------------------------------------------

def startup(cfg, gl):
    info = gl.current_user()
    user = info["username"]
    expected = cfg.get("agent_username")
    if expected and expected != user:
        raise SystemExit("GITLAB_TOKEN belongs to %r, but agent_username is %r" % (user, expected))
    cfg["_user"] = user
    cfg["_user_info"] = info
    if cfg.get("docker"):
        project = gl.project_info() or {}
        prefix = project.get("container_registry_image_prefix")
        if prefix and project.get("container_registry_access_level", "enabled") != "disabled":
            cfg["_registry_image"] = prefix
            cfg["_registry"] = prefix.split("/")[0]
            log("registry", image=prefix)
        else:
            log("registry_disabled", project=cfg.get("project_path"))
    try:
        level = gl.access_level(info["id"]) if info.get("id") is not None else None
    except Exception as e:  # noqa: BLE001
        level = None
        log("own_access_unknown", error=str(e))
    if level is not None and level < 30:
        log("warning", message="the agent's account %s has %s on the project; it needs Developer "
                               "to push and open MRs" % (user, role_name(level)))
    log("started", user=user, project=cfg.get("project_path"),
        min_role=role_name(cfg["min_access_level"]),
        max_concurrent_jobs=cfg.get("max_concurrent_jobs"),
        model=cfg.get("model") or os.environ.get("ANTHROPIC_MODEL") or "not pinned",
        reviewer_model=reviewer_model(cfg, os.environ) or "off")
    return user


def _terminate(signum, frame):
    raise SystemExit(0)


def run(cfg, once=False, dry_run=False):
    gl = Glab(cfg)
    startup(cfg, gl)
    state = StateStore(Path(cfg["work_dir"]) / "state.json", now_utc())
    scheduler = Scheduler(cfg, gl, state, Directors(gl, cfg))
    signal.signal(signal.SIGTERM, _terminate)
    try:
        while True:
            try:
                scheduler.tick(dry_run=dry_run)
            except Exception as e:  # noqa: BLE001 - keep polling
                log("tick_error", error=str(e))
                if once:
                    raise
            if once:
                scheduler.wait()
                return
            time.sleep(cfg["poll_interval_seconds"])
    finally:
        scheduler.shutdown()


def install_home(dest=None, src=None):
    """Copy the static agent config (settings, skills, fallback reviewer) into the
    agent's CLAUDE_CONFIG_DIR, merging settings.json with whatever is already there."""
    src = Path(src or REPO_ROOT / "claude-home")
    dest = Path(os.path.expanduser(dest or DEFAULT_CLAUDE_HOME))
    dest.mkdir(parents=True, exist_ok=True)
    for sub in ("skills", "agents", "hooks"):
        if (dest / sub).exists():
            shutil.rmtree(dest / sub)
        shutil.copytree(src / sub, dest / sub)
    ours = json.loads((src / "settings.json").read_text())
    path = dest / "settings.json"
    theirs = json.loads(path.read_text()) if path.exists() else {}
    merged = dict(theirs)
    for key, value in ours.items():
        if key == "env":
            env = dict(theirs.get("env") or {})
            env.update(value)
            merged["env"] = env
        elif key == "hooks":
            hooks = dict(theirs.get("hooks") or {})
            for event, entries in value.items():
                ours_cmds = {h.get("command") for e in entries for h in e.get("hooks", [])}
                kept = [e for e in hooks.get(event) or []
                        if not ({h.get("command") for h in e.get("hooks", [])} & ours_cmds)]
                hooks[event] = kept + entries
            merged["hooks"] = hooks
        elif key == "permissions":
            perms = dict(theirs.get("permissions") or {})
            for pk, pv in value.items():
                perms[pk] = sorted(set(perms.get(pk) or []) | set(pv))
            merged["permissions"] = perms
        else:
            merged[key] = value
    path.write_text(json.dumps(merged, indent=2) + "\n")
    log("installed_home", dest=str(dest))


def main(argv=None):
    p = argparse.ArgumentParser(prog="agent.poller")
    p.add_argument("command", nargs="?", default="run", choices=["run", "install-home"])
    p.add_argument("--config", help="project config JSON")
    p.add_argument("--once", action="store_true", help="run one tick, wait for its jobs, and exit")
    p.add_argument("--dry-run", action="store_true", help="print the work a tick would start, without writing")
    p.add_argument("--dest", help="install-home: target dir (default %s)" % DEFAULT_CLAUDE_HOME)
    args = p.parse_args(argv)
    if args.command == "install-home":
        dest = args.dest
        if not dest and args.config:
            dest = load_config(args.config)["claude_config_dir"]
        install_home(dest)
        return 0
    if not args.config:
        p.error("--config is required")
    run(load_config(args.config), once=args.once, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
