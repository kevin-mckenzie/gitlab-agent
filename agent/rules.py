"""Pure decision logic: which job runs next, and which label a result leads to.

No I/O here. The poller fetches GitLab data, normalises it with `normalize`,
and asks `decide`. Everything is unit tested in tests/test_rules.py.

Two identity modes (the poller picks one at startup, see poller.startup):
- shared: the agent posts as the same GitLab user as the approver, so the agent's own
  writing is told apart by text, not by author: it starts with the visible line
  AGENT_PREFIX and ends with the hidden MARKER.
- separate: the agent has its own account (e.g. a group service account), so anything
  that account wrote is the agent's. Its writing still ends with the hidden MARKER,
  which also keeps notes from an earlier shared-mode run recognisable.
Functions take `agent_user`: the agent's username in separate mode, None in shared mode.
"""
from collections import namedtuple
from datetime import datetime, timedelta, timezone

MARKER = "<!-- gitlab-agent -->"
AGENT_PREFIX = "AGENT COMMENT"
PREFIX = "agent::"
AGENT_LABELS = [
    "proposed", "request", "planning", "plan-review", "approved",
    "implementing", "in-review", "revising", "blocked", "split",
]
# If an item carries more than one agent:: label (possible where scoped labels
# aren't exclusive), the one a person is most likely to have just set wins.
LABEL_PRECEDENCE = [
    "approved", "request", "in-review", "blocked", "split",
    "planning", "implementing", "revising", "plan-review", "proposed",
]
RUNNING = {"plan": "planning", "revise": "planning", "implement": "implementing", "feedback": "revising"}
PRIORITY = ["feedback", "implement", "revise", "plan"]
RECOVER = {("issue", "planning"): "request", ("issue", "implementing"): "approved", ("mr", "revising"): "in-review"}

Action = namedtuple("Action", "kind item running_label")


# -- time ---------------------------------------------------------------------

def parse_ts(value):
    """GitLab timestamps such as 2026-12-05T10:00:00.123Z -> aware datetime."""
    if isinstance(value, datetime):
        return value
    s = value.replace("Z", "+00:00")
    # Python 3.9's fromisoformat wants 0, 3 or 6 fractional digits.
    if "." in s:
        head, rest = s.split(".", 1)
        frac, tz = rest, ""
        for sep in ("+", "-"):
            if sep in rest:
                frac, tz = rest.split(sep, 1)
                tz = sep + tz
                break
        s = head + "." + (frac + "000000")[:6] + tz
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# -- normalising --------------------------------------------------------------

def agent_label(labels):
    names = [lab[len(PREFIX):] for lab in labels or [] if lab.startswith(PREFIX)]
    for name in LABEL_PRECEDENCE:
        if name in names:
            return name
    return None


def label_setter(events, label, ignore=None):
    """Username of whoever most recently added agent::<label>, or None. Adds by `ignore`
    (the agent's own account) are skipped: startup recovery re-adds agent::approved with
    the agent's token, and the approver who set it before must still count."""
    latest = None
    for ev in events or []:
        if ev.get("action") != "add":
            continue
        if ignore and (ev.get("user") or {}).get("username") == ignore:
            continue
        if ((ev.get("label") or {}).get("name")) != PREFIX + label:
            continue
        if latest is None or parse_ts(ev["created_at"]) >= parse_ts(latest["created_at"]):
            latest = ev
    if latest is None:
        return None
    return (latest.get("user") or {}).get("username")


def normalize_note(raw):
    return {
        "id": raw["id"],
        "author": (raw.get("author") or {}).get("username"),
        "created_at": raw["created_at"],
        "body": raw.get("body") or "",
    }


def normalize(kind, raw, notes=None, events=None, agent_user=None):
    label = agent_label(raw.get("labels"))
    return {
        "kind": kind,
        "iid": raw["iid"],
        "title": raw.get("title") or "",
        "author": (raw.get("author") or {}).get("username"),
        "label": label,
        "created_at": raw["created_at"],
        "description": raw.get("description") or "",
        "source_branch": raw.get("source_branch"),
        "notes": [normalize_note(n) for n in notes or []],
        "label_setter": label_setter(events, label, ignore=agent_user) if label else None,
    }


# -- rules --------------------------------------------------------------------

def has_prefix(text):
    return (text or "").lstrip().startswith(AGENT_PREFIX)


def is_agent_text(text):
    """Written by the agent or poller: carries the marker or starts with the prefix."""
    return MARKER in (text or "") or has_prefix(text)


def is_agent_note(note, agent_user=None):
    """Written by the agent: marked text, or (separate mode) authored by its account."""
    return is_agent_text(note["body"]) or bool(agent_user and note["author"] == agent_user)


def agent_text(body, prefix=True):
    """body with the visible prefix line first (shared mode only) and the hidden marker
    last, each added only if missing."""
    body = (body or "").strip()
    if prefix and not has_prefix(body):
        body = AGENT_PREFIX + "\n\n" + body
    if MARKER not in body:
        body = body.rstrip() + "\n\n" + MARKER
    return body


def is_fully_marked(text):
    return has_prefix(text) and MARKER in (text or "")


def new_approver_comment(item, approvers, agent_user=None):
    """True if an approver wrote a note that isn't the agent's after the agent's latest note."""
    agent_times = [parse_ts(n["created_at"]) for n in item["notes"] if is_agent_note(n, agent_user)]
    last_agent = max(agent_times) if agent_times else None
    for n in item["notes"]:
        if is_agent_note(n, agent_user) or n["author"] not in approvers:
            continue
        if last_agent is None or parse_ts(n["created_at"]) > last_agent:
            return True
    return False


def agent_user(cfg):
    """The agent's username when it has its own account (separate mode), else None."""
    return cfg.get("_user") if cfg.get("_identity") == "separate" else None


def decide(items, cfg):
    """Next action for one tick, or None. Label fixes first, then jobs by priority,
    oldest item first."""
    approvers = set(cfg["approvers"])
    user = agent_user(cfg)
    reverts = []
    jobs = {k: [] for k in PRIORITY}
    for it in items:
        lab = it["label"]
        if it["kind"] == "issue":
            if lab == "request":
                jobs["plan"].append(it)
            elif lab == "plan-review" and new_approver_comment(it, approvers, user):
                jobs["revise"].append(it)
            elif lab == "approved":
                if it.get("label_setter") in approvers:
                    jobs["implement"].append(it)
                else:
                    reverts.append(it)
        elif it["kind"] == "mr":
            ours = is_agent_text(it["description"]) or bool(user and it.get("author") == user)
            if lab == "in-review" and ours and new_approver_comment(it, approvers, user):
                jobs["feedback"].append(it)
    if reverts:
        return Action("revert_approved", _oldest(reverts), "plan-review")
    for kind in PRIORITY:
        if jobs[kind]:
            return Action(kind, _oldest(jobs[kind]), RUNNING[kind])
    return None


def _oldest(items):
    return min(items, key=lambda it: (parse_ts(it["created_at"]), it["iid"]))


def revert_comment(approvers, setter):
    who = ", ".join("@" + a for a in approvers)
    return (
        "`agent::approved` was set by %s, who isn't an approver, so it was set back to "
        "`agent::plan-review`. Only %s can approve a plan."
        % ("@" + setter if setter else "someone", who)
    )


def recover(items):
    """Items left in a running label by an interrupted job -> (item, label to restore)."""
    out = []
    for it in items:
        target = RECOVER.get((it["kind"], it["label"]))
        if target:
            out.append((it, target))
    return out


def result_label(kind, outcome):
    """(label, comment or None) for a finished job. The label goes on the issue,
    or on the MR for feedback jobs; implement ok also labels the MR in-review."""
    outcome = outcome or {}
    status = outcome.get("status")
    summary = (outcome.get("summary") or "").strip()
    if kind == "implement" and status == "ok" and not outcome.get("mr_iid"):
        status = "failed"
        summary = "The agent reported success but gave no MR number. " + summary
    if kind in ("plan", "revise") and status in ("ok", "needs_info"):
        return "plan-review", None
    if kind in ("implement", "feedback") and status == "ok":
        return "in-review", None
    if kind == "implement" and status == "split" and _issue_list(outcome):
        refs = ", ".join("#%s" % i for i in _issue_list(outcome))
        return "split", (
            "Split into %s, labelled `agent::proposed`. Relabel each `agent::request` when you want "
            "it planned (suggested order above). Close this issue when you're happy with the split."
            % refs)
    if kind == "implement" and status == "needs_replan":
        return "plan-review", "The plan needs another version before it can be built:\n\n" + (summary or "(no reason given)")
    retry = "`agent::in-review`" if kind == "feedback" else "`agent::request`"
    if status is None:
        summary = summary or "The job ended without writing an outcome."
    return "blocked", (
        "The agent's **%s** job failed and needs a person.\n\n%s\n\nTo retry, relabel this %s."
        % (kind, summary or "(no reason given)", retry)
    )


def _issue_list(outcome):
    issues = outcome.get("issues")
    return [i for i in issues if isinstance(i, int)] if isinstance(issues, list) else []


def notes_to_fix(notes, user, known_ids, since, until, slack_seconds=60):
    """Ids of notes the agent posted during the job without the full agent label
    (prefix and marker): by the token's user, created between `since` (job start, no
    backward slack, so a person's comment from just before the job is safe) and
    `until` + slack, and not in known_ids (notes that existed at job start; None if
    unknown). A person's comment posted *while* the job ran can't be told apart and is
    labelled too (documented in README)."""
    lo = parse_ts(since)
    hi = parse_ts(until) + timedelta(seconds=slack_seconds)
    known = set(known_ids) if known_ids is not None else set()
    return [
        n["id"] for n in notes
        if n["id"] not in known and n["author"] == user and not is_fully_marked(n["body"])
        and lo <= parse_ts(n["created_at"]) <= hi
    ]
