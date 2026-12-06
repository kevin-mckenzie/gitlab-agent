"""Explain a failed job: collect facts from the job directory, and format the comment
the poller posts on the blocked item. `format_comment` is pure and unit tested.
"""
import json
import subprocess
from pathlib import Path

REASONS = {
    "stopped_early": "the agent ended its session before finishing: it never wrote outcome.json, "
                     "even after {nudges} reminder(s) from the stop hook",
    "max_turns": "the agent hit the max_turns limit ({max_turns} turns) before finishing",
    "timeout": "the job hit its {timeout_minutes}-minute time limit and was stopped",
    "rate_limited": "the model API was still rate limiting after {tries} tries",
    "api_error": "the model API returned an error: {detail}",
    "clone_failed": "the poller couldn't clone the repository: {detail}",
    "registry_login_failed": "the poller couldn't log in to the container registry: {detail}",
    "invalid_outcome": "the agent wrote an unreadable outcome.json: {detail}",
    "agent_failed": "the agent reported that it couldn't finish: {detail}",
    "no_mr": "the agent reported success but gave no MR number",
    "poller_error": "the poller itself hit an error: {detail}",
}

STATUSES = ("ok", "needs_info", "needs_replan", "split", "failed")
MAX_STEPS = 8
MAX_MESSAGE = 1500


# -- reading the job directory --------------------------------------------------

def read_outcome(job_dir):
    """(outcome dict or None, error text or None). Missing file -> (None, None)."""
    path = Path(job_dir) / "outcome.json"
    if not path.exists():
        return None, None
    try:
        data = json.loads(path.read_text())
    except ValueError as e:
        return None, "not valid JSON (%s)" % e
    if not isinstance(data, dict):
        return None, "not a JSON object"
    if data.get("status") not in STATUSES:
        return None, "status is %r, expected %s" % (data.get("status"), ", ".join(STATUSES))
    if data["status"] == "split" and not split_issues(data):
        return None, "status is split but issues is not a non-empty list of issue numbers"
    return data, None


def split_issues(outcome):
    """The child issue numbers of a split outcome, or [] if the list is missing or malformed."""
    issues = outcome.get("issues")
    if not isinstance(issues, list) or not all(isinstance(i, int) and not isinstance(i, bool)
                                               for i in issues):
        return []
    return issues


def find_transcript(claude_config_dir, session_id, job_dir=None):
    """The job's session transcript. By session id when known; otherwise (e.g. the job
    was killed on a timeout, so there's no JSON result) the newest transcript in the
    project folder Claude names after the job's repo path."""
    # NOTE FOR NETWORK AGENT: Claude Code keeps session transcripts in
    # $CLAUDE_CONFIG_DIR/projects/<cwd with / and . as ->/<session_id>.jsonl;
    # check on the pinned version.
    if not claude_config_dir:
        return None
    root = Path(claude_config_dir)
    if session_id:
        hits = sorted(root.glob("projects/*/%s.jsonl" % session_id))
        if hits:
            return hits[0]
    if job_dir:
        hits = list(root.glob("projects/*%s-repo/*.jsonl" % Path(job_dir).name))
        if hits:
            return max(hits, key=lambda p: p.stat().st_mtime)
    return None


def _step(name, inp):
    detail = ""
    if isinstance(inp, dict):
        for key in ("skill", "command", "file_path", "pattern", "description", "prompt"):
            if inp.get(key):
                detail = str(inp[key])
                break
    detail = " ".join(detail.split())
    if len(detail) > 100:
        detail = detail[:97] + "..."
    return ("%s %s" % (name, detail)).strip()


def last_steps(lines, n=MAX_STEPS):
    """Last n tool calls in a transcript (iterable of JSONL lines) as short strings."""
    steps = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("type") != "assistant":
            continue
        for part in (rec.get("message") or {}).get("content") or []:
            if isinstance(part, dict) and part.get("type") == "tool_use":
                steps.append(_step(part.get("name", "?"), part.get("input")))
    return steps[-n:]


def _git(repo, *args):
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL)
    return p.stdout.strip() if p.returncode == 0 else None


def unpushed_work(repo, default_branch):
    """Commits on the clone's current branch that aren't on origin, or None."""
    repo = Path(repo)
    if not (repo / ".git").exists():
        return None
    branch = _git(repo, "branch", "--show-current")
    if not branch:
        return None
    upstream = "origin/%s" % branch
    base = upstream if _git(repo, "rev-parse", "--verify", "--quiet", upstream) else "origin/%s" % default_branch
    log = _git(repo, "log", "--oneline", "%s..HEAD" % base)
    commits = [c for c in (log or "").splitlines() if c]
    dirty = bool(_git(repo, "status", "--porcelain"))
    if not commits and not dirty:
        return None
    return {"branch": branch, "commits": commits, "dirty": dirty, "branch_on_origin": base == upstream}


def collect(cfg, job_dir, reason, result=None, detail=None, duration_s=None):
    """Facts about a failed job. Every read is best effort."""
    result = result or {}
    job_dir = Path(job_dir) if job_dir else None
    facts = {
        "reason": reason,
        "detail": (detail or "").strip()[:500],
        "job_dir": str(job_dir) if job_dir else None,
        "num_turns": result.get("num_turns"),
        "cost_usd": result.get("total_cost_usd"),
        "duration_s": duration_s,
        "last_message": (result.get("result") or "").strip(),
        "denied": [],
        "steps": [],
        "nudges": 0,
        "unpushed": None,
        "max_turns": None,
        "timeout_minutes": None,
        "tries": cfg.get("rate_limit_max_tries", 5),
    }
    for d in result.get("permission_denials") or []:
        inp = d.get("tool_input") or {}
        facts["denied"].append(_step(d.get("tool_name", "?"), inp))
    if job_dir:
        try:
            facts["nudges"] = int((job_dir / "stop_nudges").read_text().strip() or 0)
        except (OSError, ValueError):
            pass
        try:
            job = json.loads((job_dir / "job.json").read_text())
            facts["max_turns"] = job.get("max_turns")
            facts["timeout_minutes"] = job.get("timeout_minutes")
        except (OSError, ValueError):
            pass
        try:
            facts["unpushed"] = unpushed_work(job_dir / "repo", cfg["default_branch"])
        except Exception:  # noqa: BLE001
            pass
    path = find_transcript(cfg.get("claude_config_dir"), result.get("session_id"), job_dir)
    if path:
        try:
            with open(path) as f:
                facts["steps"] = last_steps(f)
        except OSError:
            pass
    return facts


# -- the comment ------------------------------------------------------------------

def retry_hint(kind):
    if kind == "implement":
        return ("Set `agent::approved` to retry the build with the same plan, "
                "or `agent::request` to start over with a new plan.")
    if kind == "feedback":
        return "Fix the cause, then set `agent::in-review` on this MR; your next comment triggers the agent again."
    return "Set `agent::request` to plan again."


def _code(text):
    return "`%s`" % text.replace("`", "'")


def _fmt_reason(facts):
    template = REASONS.get(facts.get("reason"), "the job failed ({reason})")
    values = dict(facts)
    values.setdefault("detail", "")
    for key in ("max_turns", "timeout_minutes"):
        if values.get(key) is None:
            values[key] = "?"
    values["detail"] = values["detail"] or "no details"
    return template.format(**values)


def format_comment(kind, facts):
    """Markdown for the blocked item. glab.comment() adds the AGENT COMMENT prefix and marker."""
    out = ["The agent's **%s** job did not finish: %s." % (kind, _fmt_reason(facts))]

    if facts.get("steps"):
        out.append("**What it did last**")
        out.append("\n".join("%d. %s" % (i, _code(s)) for i, s in enumerate(facts["steps"], 1)))

    up = facts.get("unpushed")
    if up:
        bits = []
        if up["commits"]:
            bits.append("%d commit(s) on %s were not pushed" % (len(up["commits"]), _code(up["branch"])))
        if up["dirty"]:
            bits.append("uncommitted changes")
        lines = ["**Unpushed work:** %s. It's in %s on the agent VM." % (
            " and ".join(bits), _code(str(Path(facts["job_dir"]) / "repo")))]
        lines += ["- %s" % _code(c) for c in up["commits"][:10]]
        out.append("\n".join(lines))

    if facts.get("denied"):
        lines = ["**Commands refused by the agent's permissions** "
                 "(if a test or lint tool is missing, add it to `allowed_test_commands`):"]
        lines += ["- %s" % _code(d) for d in facts["denied"][:8]]
        out.append("\n".join(lines))

    msg = facts.get("last_message") or ""
    if msg:
        if len(msg) > MAX_MESSAGE:
            msg = msg[:MAX_MESSAGE] + "\n\n…(truncated)"
        out.append("<details><summary>The agent's last message</summary>\n\n%s\n\n</details>" % msg)

    out.append("**To retry:** %s" % retry_hint(kind))

    stats = []
    if facts.get("num_turns") is not None:
        stats.append("%s turns" % facts["num_turns"])
    if facts.get("cost_usd") is not None:
        stats.append("$%.2f" % facts["cost_usd"])
    if facts.get("duration_s") is not None:
        stats.append("%dm%02ds" % divmod(int(facts["duration_s"]), 60))
    tail = "Job: %s." % ", ".join(stats) if stats else ""
    if facts.get("job_dir"):
        tail = (tail + " Logs: %s on the agent VM." % _code(facts["job_dir"])).strip()
    if tail:
        out.append(tail)
    return "\n\n".join(out)
