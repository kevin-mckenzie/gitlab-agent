"""Thin wrapper around `glab api`: runs it, parses the JSON, retries on 429 and 5xx.

The poller never runs inside a clone, so paths name the project id explicitly
instead of glab's `:id` placeholder.
"""
import json
import os
import re
import subprocess
import time
from urllib.parse import quote, urlencode

from agent.rules import KIND_PATH, agent_text

RETRY_STATUSES = (429, 500, 502, 503, 504)

# NOTE FOR NETWORK AGENT: glab reports API errors on stderr as e.g.
# "glab: 404 Not Found (HTTP 404)". Check the format on the pinned glab version;
# the retry logic finds the status with this pattern.
_STATUS_RE = re.compile(r"HTTP (\d{3})")


class GlabError(Exception):
    def __init__(self, status, message, path):
        super().__init__("glab api %s failed (HTTP %s): %s" % (path, status, message))
        self.status = status
        self.path = path


def parse_json_stream(text):
    """Parse glab output. With --paginate glab may print one JSON array per page,
    back to back, so decode every value and flatten arrays."""
    decoder = json.JSONDecoder()
    values = []
    i, n = 0, len(text)
    while True:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        value, i = decoder.raw_decode(text, i)
        values.append(value)
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    if all(isinstance(v, list) for v in values):
        return [x for v in values for x in v]
    return values


def parse_status(text):
    m = _STATUS_RE.search(text or "")
    return int(m.group(1)) if m else None


def glab_env(cfg, base=None):
    """Environment for glab and the worker: host, token and CA bundle."""
    env = dict(os.environ if base is None else base)
    env["GITLAB_HOST"] = cfg["gitlab_url"].rstrip("/")
    if cfg.get("ca_bundle"):
        # NOTE FOR NETWORK AGENT: glab also has a per-host ca_cert setting
        # (glab config set ca_cert <path> --host <host>); SSL_CERT_FILE is used
        # here because it needs no glab config file.
        env["SSL_CERT_FILE"] = cfg["ca_bundle"]
    env.setdefault("NO_PROMPT", "1")
    env["GLAB_CHECK_UPDATE"] = "false"
    env["NO_COLOR"] = "1"
    return env


class Glab:
    def __init__(self, cfg, run=subprocess.run, sleep=time.sleep, retries=4):
        self.bin = cfg.get("glab_bin", "glab")
        self.project_id = cfg["project_id"]
        self.project = "projects/%s" % quote(str(cfg["project_id"]), safe="")
        self.env = glab_env(cfg)
        self._run = run
        self._sleep = sleep
        self.retries = retries

    # -- core ---------------------------------------------------------------

    def api(self, path, method="GET", fields=None, query=None, paginate=False):
        if query:
            path = path + ("&" if "?" in path else "?") + urlencode(query)
        cmd = [self.bin, "api", path, "-X", method]
        for key, value in _pairs(fields):
            cmd += ["-f", "%s=%s" % (key, value)]
        if paginate:
            cmd.append("--paginate")
        delay = 2
        for attempt in range(self.retries + 1):
            proc = self._run(cmd, env=self.env, capture_output=True, text=True, timeout=120)
            if proc.returncode == 0:
                return parse_json_stream(proc.stdout)
            status = parse_status(proc.stderr) or parse_status(proc.stdout)
            if status in RETRY_STATUSES and attempt < self.retries:
                self._sleep(delay)
                delay *= 2
                continue
            raise GlabError(status, (proc.stderr or proc.stdout).strip()[:500], path)
        raise AssertionError("unreachable")

    def _item(self, kind, iid):
        return "%s/%s/%s" % (self.project, KIND_PATH[kind], iid)

    # -- reads --------------------------------------------------------------

    def current_user(self):
        return self.api("user")

    def project_info(self):
        return self.api(self.project)

    def get_item(self, kind, iid):
        return self.api(self._item(kind, iid))

    def todos(self):
        """The token user's pending To-Do items on this project."""
        # NOTE FOR NETWORK AGENT: check that a service account gets To-Do items for
        # mentions, assignments and review requests on the instance (GET /todos).
        return self.api("todos", query={"project_id": self.project_id, "state": "pending",
                                        "per_page": 100}, paginate=True) or []

    def list_updated(self, kind, since_iso):
        """Issues or MRs (any state) updated after since_iso, oldest update first."""
        # NOTE FOR NETWORK AGENT: check that a new comment bumps an item's updated_at, so
        # updated_after finds replies that create no To-Do item.
        return self.api(
            "%s/%s" % (self.project, KIND_PATH[kind]),
            query={"updated_after": since_iso, "order_by": "updated_at", "sort": "asc",
                   "scope": "all", "per_page": 100},
            paginate=True,
        ) or []

    def discussions(self, kind, iid):
        return self.api(self._item(kind, iid) + "/discussions", query={"per_page": 100},
                        paginate=True) or []

    def access_level(self, user_id):
        """The user's access level on the project (inherited too); 0 if not a member."""
        # NOTE FOR NETWORK AGENT: check GET projects/:id/members/all/:user_id on the instance.
        try:
            member = self.api("%s/members/all/%s" % (self.project, user_id))
        except GlabError as e:
            if e.status == 404:
                return 0
            raise
        return int((member or {}).get("access_level") or 0)

    def user_id(self, username):
        users = self.api("users", query={"username": username}) or []
        return users[0]["id"] if users else None

    # -- writes -------------------------------------------------------------

    def comment(self, kind, iid, body):
        """Post a top-level note, marked as the agent's."""
        return self.api(self._item(kind, iid) + "/notes", method="POST",
                        fields={"body": agent_text(body)})

    def reply(self, kind, iid, discussion_id, body):
        """Reply in a thread, marked as the agent's."""
        return self.api("%s/discussions/%s/notes" % (self._item(kind, iid), discussion_id),
                        method="POST", fields={"body": agent_text(body)})

    def mark_todo_done(self, todo_id):
        return self.api("todos/%s/mark_as_done" % todo_id, method="POST")

    def award_emoji(self, kind, iid, note_id=None, name="eyes"):
        """React to a note (or the item itself). Already awarded is fine."""
        # NOTE FOR NETWORK AGENT: check the award_emoji endpoints for notes, including
        # MR diff notes, and the status returned when the emoji is already there.
        path = self._item(kind, iid)
        if note_id is not None:
            path += "/notes/%s" % note_id
        try:
            return self.api(path + "/award_emoji", method="POST", fields={"name": name})
        except GlabError as e:
            if e.status in (400, 404, 409):
                return None
            raise


def _pairs(fields):
    if not fields:
        return []
    if isinstance(fields, dict):
        return list(fields.items())
    return list(fields)
