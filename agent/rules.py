"""Pure decision logic: which job runs next, and which label a result leads to.

No I/O here. The poller fetches GitLab data, normalises it with `normalize`,
and asks `decide`. Everything is unit tested in tests/test_rules.py.

Single-identity POC: the agent posts as the same GitLab user as the approver,
so the agent's own writing is told apart by text, not by author: it starts with the
visible line AGENT_PREFIX and ends with the hidden MARKER.
"""
from collections import namedtuple
from datetime import datetime, timedelta, timezone

MARKER = "<!-- gitlab-agent -->"
AGENT_PREFIX = "AGENT COMMENT"
PREFIX = "agent::"
AGENT_LABELS = [
    "proposed", "request", "planning", "plan-review", "approved",
    "implementing", "in-review", "revising", "blocked",
]
# If an item carries more than one agent:: label (possible where scoped labels
# aren't exclusive), the one a person is most likely to have just set wins.
LABEL_PRECEDENCE = [
    "approved", "request", "in-review", "blocked",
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


def label_setter(events, label):
    """Username of whoever most recently added agent::<label>, or None."""
    latest = None
    for ev in events or []:
        if ev.get("action") != "add":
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


def normalize(kind, raw, notes=None, events=None):
    label = agent_label(raw.get("labels"))
    return {
        "kind": kind,
        "iid": raw["iid"],
        "title": raw.get("title") or "",
        "label": label,
        "created_at": raw["created_at"],
        "description": raw.get("description") or "",
        "source_branch": raw.get("source_branch"),
        "notes": [normalize_note(n) for n in notes or []],
        "label_setter": label_setter(events, label) if label else None,
    }


# -- rules --------------------------------------------------------------------

def has_prefix(text):
    return (text or "").lstrip().startswith(AGENT_PREFIX)


def is_agent_text(text):
    """Written by the agent or poller: carries the marker or starts with the prefix."""
    return MARKER in (text or "") or has_prefix(text)


def agent_text(body):
    """body with the visible prefix line first and the hidden marker last, each added
    only if missing."""
    body = (body or "").strip()
    if not has_prefix(body):
        body = AGENT_PREFIX + "\n\n" + body
    if MARKER not in body:
        body = body.rstrip() + "\n\n" + MARKER
    return body


def is_fully_marked(text):
    return has_prefix(text) and MARKER in (text or "")


def new_approver_comment(item, approvers):
    """True if an approver wrote an unmarked note after the agent's latest note."""
    agent_times = [parse_ts(n["created_at"]) for n in item["notes"] if is_agent_text(n["body"])]
    last_agent = max(agent_times) if agent_times else None
    for n in item["notes"]:
        if is_agent_text(n["body"]) or n["author"] not in approvers:
            continue
        if last_agent is None or parse_ts(n["created_at"]) > last_agent:
            return True
    return False


def decide(items, cfg):
    """Next action for one tick, or None. Label fixes first, then jobs by priority,
    oldest item first."""
    approvers = set(cfg["approvers"])
    reverts = []
    jobs = {k: [] for k in PRIORITY}
    for it in items:
        lab = it["label"]
        if it["kind"] == "issue":
            if lab == "request":
                jobs["plan"].append(it)
            elif lab == "plan-review" and new_approver_comment(it, approvers):
                jobs["revise"].append(it)
            elif lab == "approved":
                if it.get("label_setter") in approvers:
                    jobs["implement"].append(it)
                else:
                    reverts.append(it)
        elif it["kind"] == "mr":
            if lab == "in-review" and is_agent_text(it["description"]) and new_approver_comment(it, approvers):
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
    if kind == "implement" and status == "needs_replan":
        return "plan-review", "The plan needs another version before it can be built:\n\n" + (summary or "(no reason given)")
    retry = "`agent::in-review`" if kind == "feedback" else "`agent::request`"
    if status is None:
        summary = summary or "The job ended without writing an outcome."
    return "blocked", (
        "The agent's **%s** job failed and needs a person.\n\n%s\n\nTo retry, relabel this %s."
        % (kind, summary or "(no reason given)", retry)
    )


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
