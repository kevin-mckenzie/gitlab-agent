"""Pure decision logic: what counts as a request for the agent, and which work runs next.

No I/O here. The poller fetches GitLab data (To-Do items, items, discussions), normalises
it with the functions below and asks them what to do. Unit tested in tests/test_rules.py.

The agent has its own GitLab account (`agent_user`). Anything that account wrote is the
agent's; its writing also ends with the hidden MARKER.

A *trigger* is one reason to run a job on a target (an issue or MR):
- from a To-Do item: mention, assigned (issue), mr_assigned, review_requested,
  review_submitted, build_failed, unmergeable;
- from the conversation scan (no To-Do needed): mention (fallback for missing To-Do
  items), reply (in a thread the agent posted in), comment (on an item the agent is
  assigned to, authored or reviews).
Triggers on one target are grouped into a *unit*: one job handles all of them.
"""
import re
from datetime import datetime, timedelta, timezone

MARKER = "<!-- gitlab-agent -->"

TODO_TARGETS = {"Issue": "issue", "MergeRequest": "mr"}
KIND_PATH = {"issue": "issues", "mr": "merge_requests"}
DEFAULT_TODO_ACTIONS = ["mentioned", "directly_addressed", "assigned", "review_requested",
                        "review_submitted", "build_failed", "unmergeable"]
# Triggers that don't need a person's say-so: events on the agent's own MR.
SYSTEM_TRIGGERS = ("build_failed", "unmergeable")
# A unit made only of these runs read-only (no repo edits, no push).
READ_ONLY_TRIGGERS = ("assigned", "review_requested")
# NOTE FOR NETWORK AGENT: To-Do items link to the note they came from with a
# `#note_<id>` anchor in target_url. Check on the instance's GitLab version.
NOTE_ANCHOR = re.compile(r"#note_(\d+)\b")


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


def iso(dt):
    return parse_ts(dt).astimezone(timezone.utc).isoformat()


# -- agent writing --------------------------------------------------------------

def is_agent_text(text):
    return MARKER in (text or "")


def is_agent_note(note, agent_user):
    """Written by the agent: by its account, or carrying the marker."""
    return bool(agent_user and note.get("author") == agent_user) or is_agent_text(note.get("body"))


def agent_text(body):
    """body with the hidden marker as its last line (added once)."""
    body = (body or "").strip()
    if MARKER not in body:
        body = body + "\n\n" + MARKER
    return body


def mentions(text, user):
    """True if text @mentions user (not inside a longer username or an email address)."""
    if not user or not text:
        return False
    pattern = r"(?<![\w.@-])@%s(?![\w-]|\.[\w-])" % re.escape(user)
    return re.search(pattern, text, re.I) is not None


def target_key(target):
    return "%s:%s" % target


def parse_target_key(key):
    kind, iid = key.split(":", 1)
    return kind, int(iid)


def target_ref(target):
    kind, iid = target
    return ("MR !%s" if kind == "mr" else "issue #%s") % iid


# -- normalising --------------------------------------------------------------

def _user(raw):
    return (raw or {}).get("username")


def normalize_item(kind, raw):
    return {
        "kind": kind,
        "iid": raw["iid"],
        "title": raw.get("title") or "",
        "state": raw.get("state") or "opened",
        "author": _user(raw.get("author")),
        "created_at": raw.get("created_at"),
        "description": raw.get("description") or "",
        "web_url": raw.get("web_url") or "",
        "assignees": [_user(a) for a in raw.get("assignees") or [] if _user(a)],
        "reviewers": [_user(r) for r in raw.get("reviewers") or [] if _user(r)],
        "labels": list(raw.get("labels") or []),
        "source_branch": raw.get("source_branch"),
        "target_branch": raw.get("target_branch"),
        "is_fork": bool(raw.get("source_project_id") and raw.get("project_id")
                        and raw["source_project_id"] != raw["project_id"]),
        "diff_refs": raw.get("diff_refs"),
        "pipeline": ((raw.get("head_pipeline") or raw.get("pipeline") or {}).get("status")),
        "merge_status": raw.get("detailed_merge_status") or raw.get("merge_status"),
    }


def normalize_discussions(raw):
    """GitLab discussions -> flat list of notes, oldest first, system notes dropped."""
    out = []
    for d in raw or []:
        for n in d.get("notes") or []:
            if n.get("system"):
                continue
            author = n.get("author") or {}
            out.append({
                "id": n["id"],
                "discussion_id": d.get("id"),
                "author": author.get("username"),
                "author_id": author.get("id"),
                "created_at": n["created_at"],
                "body": n.get("body") or "",
                "position": n.get("position"),
                "resolvable": bool(n.get("resolvable")),
                "resolved": bool(n.get("resolved")),
            })
    out.sort(key=lambda n: (parse_ts(n["created_at"]), n["id"]))
    return out


def normalize_todo(raw):
    target = raw.get("target") or {}
    author = raw.get("author") or {}
    m = NOTE_ANCHOR.search(raw.get("target_url") or "")
    return {
        "id": raw["id"],
        "action": raw.get("action_name"),
        "kind": TODO_TARGETS.get(raw.get("target_type")),
        "iid": target.get("iid"),
        "author": author.get("username"),
        "author_id": author.get("id"),
        "note_id": int(m.group(1)) if m else None,
        "body": raw.get("body") or "",
        "created_at": raw["created_at"],
    }


def todo_type(todo):
    """The trigger type a To-Do item stands for, or None if the agent doesn't act on it."""
    action, kind = todo["action"], todo["kind"]
    if kind is None or todo["iid"] is None:
        return None
    if action in ("mentioned", "directly_addressed"):
        return "mention"
    if action == "assigned":
        return "assigned" if kind == "issue" else "mr_assigned"
    if action in ("review_requested", "review_submitted", "build_failed", "unmergeable"):
        return action if kind == "mr" else None
    return None


# -- triggers -----------------------------------------------------------------

def trigger(type_, target, created_at, author=None, author_id=None, note=None, note_id=None,
            todo_id=None, body=""):
    """One request. note: the normalised note it came from, if known; note_id: its id when
    the note itself isn't available. Without either, a mention is in the description."""
    if note:
        note_id, body = note["id"], note["body"]
    if note_id is not None:
        source = ("note", note_id)
    elif type_ == "mention":
        source = ("description",)
    else:
        source = ("todo", todo_id)
    return {
        "type": type_,
        "target": target,
        "source": source,
        "author": author,
        "author_id": author_id,
        "created_at": created_at,
        "note_id": note_id,
        "discussion_id": note.get("discussion_id") if note else None,
        "body": body,
        "position": note.get("position") if note else None,
        "todo_ids": [todo_id] if todo_id is not None else [],
    }


def owns(item, agent_user):
    """The agent's own work: an issue assigned to it, or an MR it authored or is assigned."""
    if not agent_user:
        return False
    return (item["kind"] == "mr" and item["author"] == agent_user) or agent_user in item["assignees"]


def is_watched(item, agent_user):
    """Items whose every comment is for the agent: its own, and MRs it reviews."""
    return owns(item, agent_user) or bool(agent_user and agent_user in item["reviewers"])


def scan_triggers(item, notes, agent_user, handled_since, is_director, ignore_users=()):
    """Triggers found by reading the item's conversation (no To-Do item needed).

    A note counts if it is newer than handled_since, isn't the agent's or from ignore_users,
    is by a director (is_director(username, user_id) -> bool), and it @mentions the agent,
    or replies in a thread with an agent note, or is on an open item the agent is watching.
    """
    target = (item["kind"], item["iid"])
    since = parse_ts(handled_since)
    skip = set(ignore_users or ()) | {agent_user}
    agent_threads = {n["discussion_id"] for n in notes if is_agent_note(n, agent_user)}
    watched = is_watched(item, agent_user) and item["state"] == "opened"
    out = []
    if (item.get("created_at") and parse_ts(item["created_at"]) > since
            and item["author"] not in skip and mentions(item["description"], agent_user)
            and is_director(item["author"], None)):
        out.append(trigger("mention", target, item["created_at"], author=item["author"],
                           body=item["description"]))
    for n in notes:
        if is_agent_note(n, agent_user) or n["author"] in skip:
            continue
        if parse_ts(n["created_at"]) <= since:
            continue
        if mentions(n["body"], agent_user):
            kind = "mention"
        elif n["discussion_id"] in agent_threads:
            kind = "reply"
        elif watched:
            kind = "comment"
        else:
            continue
        if not is_director(n["author"], n["author_id"]):
            continue
        out.append(trigger(kind, target, n["created_at"], author=n["author"],
                           author_id=n["author_id"], note=n))
    return out


def todo_triggers(todos, item, notes, agent_user, is_director, ignore_users=(), handled=None):
    """(triggers, refusals, ignored_todo_ids) for one target's To-Do items.

    refusals: triggers from people who may not direct the agent (one polite reply each);
    ignored: To-Do items to mark done without acting (unsupported, from the agent itself, or
    a mention a job already handled: the scan can see a note before GitLab files its To-Do).
    handled: the target's handled watermark, or None if no job has handled it yet."""
    target = (item["kind"], item["iid"])
    by_id = {n["id"]: n for n in notes}
    skip = set(ignore_users or ()) | {agent_user}
    triggers, refusals, ignored = [], [], []
    for todo in todos:
        kind = todo_type(todo)
        if kind is None:
            ignored.append(todo["id"])
            continue
        note = by_id.get(todo["note_id"])
        src = note or todo
        author, author_id = src["author"], src["author_id"]
        if note:
            body = ""
        elif todo["note_id"] is None and kind == "mention":
            body = item["description"]
        else:
            body = todo["body"]
        # A note id the discussions don't have (deleted, or not visible) is kept, so the
        # trigger isn't taken for a mention in the description.
        t = trigger(kind, target, note["created_at"] if note else todo["created_at"],
                    author=author, author_id=author_id, note=note, note_id=todo["note_id"],
                    todo_id=todo["id"], body=body)
        if kind == "mention" and handled and parse_ts(t["created_at"]) <= parse_ts(handled):
            ignored.append(todo["id"])
        elif kind in SYSTEM_TRIGGERS:  # pipeline/merge events: only on the agent's own MRs
            if owns(item, agent_user):
                triggers.append(t)
            else:
                ignored.append(todo["id"])
        elif author in skip:
            ignored.append(todo["id"])
        elif is_director(author, author_id):
            triggers.append(t)
        else:
            refusals.append(t)
    return triggers, refusals, ignored


def merge_triggers(*lists):
    """Deduplicate by source (keeping every To-Do id), oldest first."""
    merged = {}
    for lst in lists:
        for t in lst:
            have = merged.get(t["source"])
            if have:
                have["todo_ids"] = sorted(set(have["todo_ids"]) | set(t["todo_ids"]))
            else:
                merged[t["source"]] = dict(t, todo_ids=list(t["todo_ids"]))
    return sorted(merged.values(), key=lambda t: (parse_ts(t["created_at"]), t["note_id"] or 0))


def job_mode(triggers):
    """'read' when every trigger asks only for a plan or a review, else 'write'."""
    if triggers and all(t["type"] in READ_ONLY_TRIGGERS for t in triggers):
        return "read"
    return "write"


def make_unit(item, notes, triggers):
    return {
        "target": (item["kind"], item["iid"]),
        "item": item,
        "notes": notes,
        "triggers": triggers,
        "todo_ids": sorted({i for t in triggers for i in t["todo_ids"]}),
        "mode": job_mode(triggers),
        "oldest": min(parse_ts(t["created_at"]) for t in triggers),
    }


def handled_until(triggers, current=None):
    """New handled watermark for a target after a job consumed these triggers."""
    times = [parse_ts(t["created_at"]) for t in triggers]
    if current:
        times.append(parse_ts(current))
    return iso(max(times)) if times else current


# -- scheduling ---------------------------------------------------------------

def over_hourly_cap(history, target, now, max_per_hour):
    """True if the target ran max_per_hour jobs in the hour before now (history: target ->
    start times)."""
    if not max_per_hour:
        return False
    hour_ago = parse_ts(now) - timedelta(hours=1)
    return sum(1 for t in history.get(target, []) if parse_ts(t) > hour_ago) >= max_per_hour


def plan_work(units, slots):
    """(start, deferred): up to `slots` units to start now, oldest request first, and the rest."""
    ordered = sorted(units, key=lambda u: (u["oldest"], u["target"]))
    slots = max(0, slots)
    return ordered[:slots], ordered[slots:]


# -- after a job --------------------------------------------------------------

def reply_target(triggers):
    """(discussion_id, author) to answer in: the first trigger with a thread, else the
    first trigger's author for a top-level comment."""
    for t in triggers:
        if t["discussion_id"]:
            return t["discussion_id"], t["author"]
    return None, (triggers[0]["author"] if triggers else None)


def fallback_reply(outcome, posted):
    """Text the poller posts when the agent finished without writing on the item itself,
    or None. A failed job is handled separately (diagnosis)."""
    status = outcome.get("status")
    if posted or status in ("no_reply", "failed"):
        return None
    summary = (outcome.get("summary") or "").strip() or "Done."
    issues = outcome.get("issues") or []
    if status == "split" and issues:
        summary += "\n\nFiled: %s" % ", ".join("#%s" % i for i in issues)
    if outcome.get("mr_iid"):
        summary += "\n\nMR: !%s" % outcome["mr_iid"]
    return summary


def refusal_text(author, min_role):
    return ("Sorry @%s, I only take requests from project members with the %s role or higher. "
            "Ask one of them to mention me if you'd like me to pick this up." % (author, min_role))
