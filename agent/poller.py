"""The poller: one process per project. Reads GitLab, runs one job at a time, moves labels.

    python3 -m agent.poller --config ~/.config/gitlab-agent/<project>.json [--once] [--dry-run]
    python3 -m agent.poller --config ... setup-labels
    python3 -m agent.poller install-home
"""
import argparse
import json
import os
import re
import shutil
import signal
import string
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from agent import diagnose, rules
from agent.glab import Glab, glab_env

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
    "max_turns": {"plan": 60, "implement": 200, "feedback": 120},
    "timeout_minutes": {"plan": 20, "implement": 120, "feedback": 60},
    "rate_limit_cooldown_seconds": 180,
    "rate_limit_max_tries": 5,
    "max_stop_nudges": 3,
    "max_new_issues_per_job": 3,
    "max_split_issues": 5,
    "identity": "auto",
}
IDENTITIES = ("auto", "shared", "separate")
REVIEWER_MODEL_ENV = "GITLAB_AGENT_REVIEWER_MODEL"
REVIEWER_JOBS = ("implement", "feedback")
REQUIRED = ["gitlab_url", "project_id", "project_path", "default_branch", "approvers", "work_dir", "test_command"]

READ_TOOLS = ["Read", "Glob", "Grep", "Bash(glab *)", "Bash(git log *)", "Bash(git show *)",
              "Bash(git grep *)", "Bash(git diff *)", "Bash(git status *)", "Bash(cat *)"]
# NOTE FOR NETWORK AGENT: check the rule syntax (Bash(git *) or Bash(git:*)) and the
# subagent tool name (Agent or Task) on the pinned Claude Code version.
WRITE_TOOLS = ["Edit", "Write", "Bash(git *)", "Agent", "Skill"]
DOCKER_WRITE_TOOLS = ["Bash(docker *)"]
# Plan jobs stay read-only: they may only look at what Docker has.
DOCKER_READ_TOOLS = ["Bash(docker version*)", "Bash(docker info*)", "Bash(docker images*)",
                     "Bash(docker image ls*)", "Bash(docker image inspect *)", "Bash(docker buildx version*)"]

LABEL_COLORS = {
    "proposed": ("#a8d695", "Filed by the agent; a person decides"),
    "request": ("#428bca", "Please plan this"),
    "planning": ("#f0ad4e", "Plan job running"),
    "plan-review": ("#5843ad", "Plan posted; waiting for an approver"),
    "approved": ("#69d100", "Approver accepted the plan"),
    "implementing": ("#f0ad4e", "Implement job running"),
    "in-review": ("#004e00", "MR is ready for review"),
    "revising": ("#f0ad4e", "Feedback job running"),
    "blocked": ("#d9534f", "Needs a person; reason in a comment"),
    "split": ("#8fbc8f", "Split into child issues; close when happy with the split"),
}


# -- small helpers --------------------------------------------------------------

def log(event, **fields):
    rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event}
    rec.update(fields)
    print(json.dumps(rec, default=str), flush=True)


def now_utc():
    return datetime.now(timezone.utc)


def load_config(path):
    with open(os.path.expanduser(path)) as f:
        cfg = json.load(f)
    missing = [k for k in REQUIRED if k not in cfg]
    if missing:
        raise SystemExit("config %s is missing: %s" % (path, ", ".join(missing)))
    merged = dict(DEFAULTS)
    merged.update(cfg)
    for key in ("max_turns", "timeout_minutes"):
        d = dict(DEFAULTS[key])
        d.update(cfg.get(key) or {})
        merged[key] = d
    for key in ("work_dir", "ca_bundle", "claude_config_dir"):
        if merged.get(key):
            merged[key] = os.path.expanduser(merged[key])
    return merged


def job_family(kind):
    """max_turns/timeout keys: revise shares plan's limits."""
    return "plan" if kind == "revise" else kind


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


def shared_identity(cfg):
    """True when the agent posts as an approver's own account (see rules module docstring)."""
    return cfg.get("_identity", "shared") == "shared"


def resolve_identity(cfg, user):
    """'shared' or 'separate' for the token's user. auto: shared if the token belongs to an
    approver (their comments and the agent's share an author), else separate."""
    mode = cfg.get("identity") or "auto"
    if mode not in IDENTITIES:
        raise SystemExit("identity must be one of %s, not %r" % (", ".join(IDENTITIES), mode))
    is_approver = user in cfg["approvers"]
    if mode == "auto":
        return "shared" if is_approver else "separate"
    if mode == "separate" and is_approver:
        raise SystemExit("identity is 'separate' but the token's user %r is an approver; use the "
                         "agent's own account's token, or identity 'shared'" % user)
    return mode


def identity_env(cfg, base):
    """Separate mode: commits are authored by the agent's account, not the Linux user's git
    identity. Shared mode: unchanged."""
    env = dict(base)
    if shared_identity(cfg):
        return env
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


def identity_text(cfg):
    """(IDENTITY_NOTE, AGENT_LABEL_RULE) for CLAUDE.md."""
    marker = "`%s`" % rules.MARKER
    if shared_identity(cfg):
        return ("You post as the same GitLab user as the approvers, so label everything you "
                "write on GitLab (issue and MR comments, thread replies, MR descriptions, new "
                "issues).",
                "Label it like this: the **first line** is exactly `%s`, and the **last line** is "
                "exactly %s. Comments that start with `%s` or carry that marker are yours (or the "
                "poller's); comments without them are from people."
                % (rules.AGENT_PREFIX, marker, rules.AGENT_PREFIX))
    return ("You post as GitLab user `%s`, your own account; the approvers are other people. "
            "Comments by `%s` are yours (or the poller's)." % (cfg.get("_user"), cfg.get("_user")),
            "Label everything you write on GitLab (issue and MR comments, thread replies, MR "
            "descriptions, new issues): the **last line** is exactly %s. Don't add an "
            "`%s` line." % (marker, rules.AGENT_PREFIX))


def allowed_tools(kind, cfg, job_dir):
    tools = list(READ_TOOLS)
    # Every job may write inside the job dir (outcome.json, comment drafts).
    # File-path rules are Edit(...) rules; they cover Write too. "//" = absolute path.
    tools.append("Edit(/%s/**)" % str(job_dir))
    docker = bool(cfg.get("docker"))
    if kind in ("implement", "feedback"):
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
    lines = ["- Docker is available (the host's system daemon). Use `docker run --rm`, and remove "
             "any container you start."]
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


def template_values(cfg, item, kind, job_dir, branch, reviewer=None):
    identity_note, label_rule = identity_text(cfg)
    return {
        "IDENTITY_NOTE": identity_note,
        "AGENT_LABEL_RULE": label_rule,
        "DOCKER_NOTES": docker_notes(cfg),
        "REGISTRY": cfg.get("_registry") or "",
        "REGISTRY_IMAGE": cfg.get("_registry_image") or "",
        "PROJECT_PATH": cfg["project_path"],
        "APPROVERS": ", ".join(cfg["approvers"]),
        "BRANCH_PREFIX": cfg["branch_prefix"],
        "DEFAULT_BRANCH": cfg["default_branch"],
        "TEST_COMMAND": cfg["test_command"],
        "SCOPED_TEST_HINT": cfg.get("scoped_test_hint") or "",
        "SIMPLIFY": "on" if cfg.get("simplify") else "off",
        "REVIEWER": "on (model %s)" % reviewer if reviewer else "off",
        "MAX_NEW_ISSUES": str(cfg["max_new_issues_per_job"]),
        "MAX_SPLIT_ISSUES": str(cfg.get("max_split_issues") or DEFAULTS["max_split_issues"]),
        "MARKER": rules.MARKER,
        "JOB_DIR": str(job_dir),
        "OUTCOME": str(Path(job_dir) / "outcome.json"),
        "IID": str(item["iid"]),
        "MR_IID": str(item["iid"]) if kind == "feedback" else "",
        "BRANCH": branch or "",
    }


def render_braces(text, values):
    """{{KEY}} templates (CLAUDE.md)."""
    return re.sub(r"\{\{([A-Z_]+)\}\}", lambda m: values.get(m.group(1), m.group(0)), text)


def render_prompt(kind, values, prompts_dir=None):
    prompts_dir = Path(prompts_dir or REPO_ROOT / "prompts")
    text = (prompts_dir / ("%s.md" % kind)).read_text()
    return string.Template(text).safe_substitute(values)


def render_system(values, home_src=None):
    src = Path(home_src or REPO_ROOT / "claude-home") / "CLAUDE.md.tmpl"
    return render_braces(src.read_text(), values)


# -- running claude ----------------------------------------------------------

RATE_RE = re.compile(r"rate.?limit|\b429\b|overloaded", re.I)


def claude_argv(cfg, kind, job_dir, system_prompt, resume=None, reviewer=None):
    prompt = "Continue the job." if resume else "Read and follow %s" % (Path(job_dir) / "prompt.md")
    fam = job_family(kind)
    argv = [cfg["claude_bin"], "-p", prompt,
            "--output-format", "json",
            "--max-turns", str(cfg["max_turns"].get(fam, 100)),
            "--permission-mode", "acceptEdits" if kind in ("implement", "feedback") else "default",
            "--allowedTools", ",".join(allowed_tools(kind, cfg, job_dir)),
            "--add-dir", str(job_dir),
            "--append-system-prompt", system_prompt]
    if cfg.get("model"):
        argv += ["--model", cfg["model"]]
    if reviewer and kind in REVIEWER_JOBS:
        # Overrides the same-named agent file in CLAUDE_CONFIG_DIR/agents for this session only.
        argv += ["--agents", json.dumps({"reviewer": reviewer_agent(reviewer)})]
    if resume:
        argv += ["--resume", resume]
    return argv


def run_process(argv, cwd, env, timeout):
    """Run in its own process group; kill the whole group on timeout.
    Returns (returncode or None on timeout, stdout, stderr)."""
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True)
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


def run_claude(cfg, kind, job_dir, env, system_prompt, sleep=time.sleep, reviewer=None):
    """Run the worker, resuming after rate limits. Returns (status, last result dict);
    status is 'done', 'timeout' or 'rate_limited'."""
    job_dir = Path(job_dir)
    timeout = cfg["timeout_minutes"].get(job_family(kind), 60) * 60
    deadline = time.monotonic() + timeout
    session = None
    result = {}
    tries = cfg.get("rate_limit_max_tries", 5)
    for attempt in range(1, tries + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "timeout", result
        argv = claude_argv(cfg, kind, job_dir, system_prompt, resume=session, reviewer=reviewer)
        rc, out, err = run_process(argv, cwd=str(job_dir / "repo"), env=env, timeout=remaining)
        (job_dir / "claude.json").write_text(out or "")
        if attempt > 1:
            (job_dir / ("claude-%d.json" % attempt)).write_text(out or "")
        if err:
            with open(job_dir / "claude.stderr", "a") as f:
                f.write(err)
        result = parse_claude_output(out)
        log("claude_run", kind=kind, attempt=attempt, returncode=rc,
            subtype=result.get("subtype"), is_error=result.get("is_error"),
            num_turns=result.get("num_turns"), cost_usd=result.get("total_cost_usd"),
            session_id=result.get("session_id"))
        if rc is None:
            return "timeout", result
        if not is_rate_limited(rc, result, out, err):
            return "done", result
        session = result.get("session_id") or session
        if attempt < tries:
            log("rate_limited", kind=kind, attempt=attempt,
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


def run_job(cfg, action, base_env=None, sleep=time.sleep):
    """Clone, render, run claude, read the outcome. Never raises for job failures.
    Returns (job_dir, outcome, facts); facts is None on success, else a diagnose.collect()
    dict explaining the failure."""
    kind, item = action.kind, action.item
    started = time.monotonic()
    stamp = now_utc().strftime("%Y%m%d-%H%M%S")
    job_dir = Path(cfg["work_dir"]) / "jobs" / ("%s-%s-%s" % (stamp, kind, item["iid"]))
    job_dir.mkdir(parents=True, exist_ok=False)

    def fail(reason, detail=None, result=None, summary=None):
        facts = diagnose.collect(cfg, job_dir, reason, result=result, detail=detail,
                                 duration_s=time.monotonic() - started)
        return job_dir, {"status": "failed", "summary": summary or detail or reason}, facts

    if kind == "feedback":
        branch = item["source_branch"]
    elif kind == "implement":
        branch = branch_name(cfg, item["iid"], item["title"])
    else:
        branch = None
    clone_branch = branch if kind == "feedback" else cfg["default_branch"]
    fam = job_family(kind)
    (job_dir / "job.json").write_text(json.dumps({
        "kind": kind, "iid": item["iid"], "branch": branch,
        "outcome": str(job_dir / "outcome.json"),
        "max_stop_nudges": cfg.get("max_stop_nudges", 3),
        "max_turns": cfg["max_turns"].get(fam), "timeout_minutes": cfg["timeout_minutes"].get(fam),
    }, indent=2))

    env = glab_env(cfg, base_env)
    env = git_env(cfg, env)
    env = identity_env(cfg, env)
    env["CLAUDE_CONFIG_DIR"] = cfg["claude_config_dir"]
    env["AGENT_JOB_DIR"] = str(job_dir)
    if not env.get("GITLAB_TOKEN"):
        return fail("poller_error", "GITLAB_TOKEN is not set for the poller.")

    clone = subprocess.run(["git", "clone", "--quiet", "--branch", clone_branch, repo_url(cfg),
                            str(job_dir / "repo")], env=env, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL)
    if clone.returncode != 0:
        return fail("clone_failed", clone.stderr.strip()[-500:])

    docker_error = setup_docker(cfg, job_dir, env)
    try:
        if docker_error:
            return fail("registry_login_failed", docker_error)
        reviewer = reviewer_model(cfg, env) if kind in REVIEWER_JOBS else None
        values = template_values(cfg, item, kind, job_dir, branch, reviewer=reviewer)
        (job_dir / "prompt.md").write_text(render_prompt(kind, values))
        system_prompt = render_system(values)
        status, result = run_claude(cfg, kind, job_dir, env, system_prompt, sleep=sleep,
                                    reviewer=reviewer)
        if status == "timeout":
            return fail("timeout", result=result)
        if status == "rate_limited":
            return fail("rate_limited", result=result)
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
        if kind == "implement" and outcome["status"] == "ok" and not outcome.get("mr_iid"):
            facts = diagnose.collect(cfg, job_dir, "no_mr", result=result,
                                     duration_s=time.monotonic() - started)
            return job_dir, outcome, facts
        return job_dir, outcome, None
    finally:
        cleanup_docker(job_dir)


def note_ids(gl, kind, iid):
    """Ids of the item's notes right now, or None if they can't be read."""
    try:
        return {n["id"] for n in gl.notes(kind, iid)}
    except Exception as e:  # noqa: BLE001
        log("note_snapshot_failed", kind=kind, iid=iid, error=str(e))
        return None


def label_agent_writing(gl, user, kind, iid, known_ids, since, until):
    """Safety net: give notes the agent posted during the job the full agent label
    (AGENT COMMENT prefix + marker), and the MR description too."""
    try:
        notes = [rules.normalize_note(n) for n in gl.notes(kind, iid)]
        for nid in rules.notes_to_fix(notes, user, known_ids, since, until):
            body = next(n["body"] for n in notes if n["id"] == nid)
            gl.edit_note(kind, iid, nid, rules.agent_text(body))
            log("agent_label_added", kind=kind, iid=iid, note_id=nid)
        if kind == "mr":
            desc = gl.get_item("mr", iid).get("description") or ""
            if not rules.is_fully_marked(desc):
                gl.update_description("mr", iid, rules.agent_text(desc))
                log("agent_label_added", kind=kind, iid=iid, field="description")
    except Exception as e:  # noqa: BLE001 - best effort, never fails a job
        log("agent_label_failed", kind=kind, iid=iid, error=str(e))


def label_followups(gl, user, since):
    """Safety net for follow-up issues the agent filed during the job."""
    try:
        for raw in gl.items_created_after("issue", rules.PREFIX + "proposed", since.isoformat()):
            desc = raw.get("description") or ""
            if (raw.get("author") or {}).get("username") == user and not rules.is_fully_marked(desc):
                gl.update_description("issue", raw["iid"], rules.agent_text(desc))
                log("agent_label_added", kind="issue", iid=raw["iid"], field="description")
    except Exception as e:  # noqa: BLE001
        log("agent_label_failed", kind="followups", error=str(e))


def execute(cfg, gl, user, action, sleep=time.sleep):
    item = action.item
    iid = item["iid"]
    if action.kind == "revert_approved":
        gl.set_label("issue", iid, "plan-review")
        gl.comment("issue", iid, rules.revert_comment(cfg["approvers"], item.get("label_setter")))
        log("reverted_approval", iid=iid, setter=item.get("label_setter"))
        return
    target = "mr" if action.kind == "feedback" else "issue"
    gl.set_label(target, iid, action.running_label)
    known = note_ids(gl, target, iid)
    started = now_utc()
    log("job_start", kind=action.kind, target=target, iid=iid)
    try:
        job_dir, outcome, facts = run_job(cfg, action, sleep=sleep)
    except Exception as e:  # noqa: BLE001
        job_dir, outcome = None, {"status": "failed", "summary": "Poller error: %s" % e}
        facts = diagnose.collect(cfg, None, "poller_error", detail=str(e))
    finished = now_utc()
    label, comment = rules.result_label(action.kind, outcome)
    if label == "blocked":
        if facts is None:
            facts = diagnose.collect(cfg, job_dir, "agent_failed", detail=outcome.get("summary"))
        comment = diagnose.format_comment(action.kind, facts)
        if job_dir:
            try:
                (Path(job_dir) / "diagnosis.md").write_text(comment + "\n")
            except OSError:
                pass
    log("job_end", kind=action.kind, iid=iid, job_dir=str(job_dir), status=outcome.get("status"),
        label=label, reason=(facts or {}).get("reason"),
        last_step=((facts or {}).get("steps") or [None])[-1],
        summary=(outcome.get("summary") or "")[:300])
    if comment:
        gl.comment(target, iid, comment)
    gl.set_label(target, iid, label)
    mr_iid = outcome.get("mr_iid")
    if action.kind == "implement" and label == "in-review":
        gl.set_label("mr", mr_iid, "in-review")
    if not shared_identity(cfg):
        return  # the agent's own account: its writing is told apart by author
    label_agent_writing(gl, user, target, iid, known, started, finished)
    if action.kind == "implement" and mr_iid:
        # The MR may be new or (on a retry) existing: no snapshot, the time bound decides.
        label_agent_writing(gl, user, "mr", mr_iid, None, started, finished)
    if action.kind in ("implement", "feedback"):
        label_followups(gl, user, started)


# -- poller ---------------------------------------------------------------------

def fetch(gl, wanted, agent_user=None):
    """wanted: [(kind, label, with_notes, with_events)] -> normalised items, deduped.
    agent_user: the agent's own account (separate mode), whose label events are ignored."""
    items, seen = [], set()
    for kind, label, with_notes, with_events in wanted:
        for raw in gl.list_items(kind, rules.PREFIX + label):
            key = (kind, raw["iid"])
            if key in seen:
                continue
            item_label = rules.agent_label(raw.get("labels"))
            if item_label != label:
                continue  # listed under another label it also carries; handled there
            seen.add(key)
            notes = gl.notes(kind, raw["iid"]) if with_notes else None
            events = gl.label_events(kind, raw["iid"]) if with_events else None
            items.append(rules.normalize(kind, raw, notes, events, agent_user=agent_user))
    return items


TICK_QUERY = [
    ("mr", "in-review", True, False),
    ("issue", "approved", False, True),
    ("issue", "plan-review", True, False),
    ("issue", "request", False, False),
]
RECOVER_QUERY = [
    ("issue", "planning", False, False),
    ("issue", "implementing", False, False),
    ("mr", "revising", False, False),
]


def startup(cfg, gl, dry_run=False):
    info = gl.current_user()
    user = info["username"]
    cfg["_user"] = user
    cfg["_user_info"] = info
    cfg["_identity"] = resolve_identity(cfg, user)
    gl.agent_prefix = shared_identity(cfg)
    if cfg.get("docker"):
        info = gl.project_info() or {}
        prefix = info.get("container_registry_image_prefix")
        if prefix and info.get("container_registry_access_level", "enabled") != "disabled":
            cfg["_registry_image"] = prefix
            cfg["_registry"] = prefix.split("/")[0]
            log("registry", image=prefix)
        else:
            log("registry_disabled", project=cfg.get("project_path"))
    for name in cfg["approvers"]:
        if not gl.user_exists(name):
            raise SystemExit("approver %r is not a user on %s" % (name, cfg["gitlab_url"]))
    for item, label in rules.recover(fetch(gl, RECOVER_QUERY, rules.agent_user(cfg))):
        log("recover", kind=item["kind"], iid=item["iid"], frm=item["label"], to=label, dry_run=dry_run)
        if not dry_run:
            gl.set_label(item["kind"], item["iid"], label)
    log("started", user=user, identity=cfg["_identity"], project=cfg.get("project_path"),
        approvers=cfg["approvers"],
        model=cfg.get("model") or os.environ.get("ANTHROPIC_MODEL") or "not pinned",
        reviewer_model=reviewer_model(cfg, os.environ) or "off")
    return user


def tick(cfg, gl, user, dry_run=False, sleep=time.sleep):
    action = rules.decide(fetch(gl, TICK_QUERY, rules.agent_user(cfg)), cfg)
    if action is None:
        log("idle")
        return None
    log("action", kind=action.kind, item_kind=action.item["kind"], iid=action.item["iid"], dry_run=dry_run)
    if not dry_run:
        execute(cfg, gl, user, action, sleep=sleep)
    return action


def run(cfg, once=False, dry_run=False):
    gl = Glab(cfg)
    user = startup(cfg, gl, dry_run=dry_run)
    while True:
        try:
            tick(cfg, gl, user, dry_run=dry_run)
        except Exception as e:  # noqa: BLE001 - keep polling
            log("tick_error", error=str(e))
            if once:
                raise
        if once:
            return
        time.sleep(cfg["poll_interval_seconds"])


def setup_labels(cfg):
    gl = Glab(cfg)
    for name in rules.AGENT_LABELS:
        color, desc = LABEL_COLORS[name]
        gl.create_label(rules.PREFIX + name, color, desc)
        log("label", name=rules.PREFIX + name)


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
    p.add_argument("command", nargs="?", default="run", choices=["run", "setup-labels", "install-home"])
    p.add_argument("--config", help="project config JSON")
    p.add_argument("--once", action="store_true", help="run one tick and exit")
    p.add_argument("--dry-run", action="store_true", help="print the action without running it")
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
    cfg = load_config(args.config)
    if args.command == "setup-labels":
        setup_labels(cfg)
        return 0
    run(cfg, once=args.once, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
