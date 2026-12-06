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

from agent.rules import AGENT_LABELS, PREFIX, agent_text

RETRY_STATUSES = (429, 500, 502, 503, 504)
KIND_PATH = {"issue": "issues", "mr": "merge_requests"}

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
        self.project = "projects/%s" % quote(str(cfg["project_id"]), safe="")
        self.env = glab_env(cfg)
        self._run = run
        self._sleep = sleep
        self.retries = retries
        # Visible AGENT COMMENT line on comments: shared identity only (set by poller.startup).
        self.agent_prefix = True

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

    def user_exists(self, username):
        return bool(self.api("users", query={"username": username}))

    def project_info(self):
        return self.api(self.project)

    def list_items(self, kind, label):
        return self.api(
            "%s/%s" % (self.project, KIND_PATH[kind]),
            query={"state": "opened", "labels": label, "per_page": 100},
            paginate=True,
        ) or []

    def items_created_after(self, kind, label, since_iso):
        return self.api(
            "%s/%s" % (self.project, KIND_PATH[kind]),
            query={"labels": label, "created_after": since_iso, "per_page": 100},
            paginate=True,
        ) or []

    def get_item(self, kind, iid):
        return self.api(self._item(kind, iid))

    def notes(self, kind, iid):
        """User notes, oldest first, system notes dropped."""
        raw = self.api(
            self._item(kind, iid) + "/notes",
            query={"sort": "asc", "order_by": "created_at", "per_page": 100},
            paginate=True,
        ) or []
        return [n for n in raw if not n.get("system")]

    def label_events(self, kind, iid):
        # NOTE FOR NETWORK AGENT: check resource_label_events against /help/api.
        return self.api(
            self._item(kind, iid) + "/resource_label_events",
            query={"per_page": 100},
            paginate=True,
        ) or []

    # -- writes -------------------------------------------------------------

    def set_label(self, kind, iid, new):
        """Make agent::<new> the only agent:: label. Removing the others explicitly
        also covers instances where scoped labels aren't exclusive (GitLab Free)."""
        others = [PREFIX + name for name in AGENT_LABELS if name != new]
        return self.api(
            self._item(kind, iid),
            method="PUT",
            fields={"add_labels": PREFIX + new, "remove_labels": ",".join(others)},
        )

    def comment(self, kind, iid, body):
        """Post a note labelled as the agent's (hidden marker, plus the AGENT COMMENT prefix
        in shared mode)."""
        return self.api(self._item(kind, iid) + "/notes", method="POST",
                        fields={"body": agent_text(body, prefix=self.agent_prefix)})

    def edit_note(self, kind, iid, note_id, body):
        return self.api(
            "%s/notes/%s" % (self._item(kind, iid), note_id), method="PUT", fields={"body": body}
        )

    def update_description(self, kind, iid, description):
        return self.api(self._item(kind, iid), method="PUT", fields={"description": description})

    def create_label(self, name, color, description):
        try:
            return self.api(
                self.project + "/labels",
                method="POST",
                fields={"name": name, "color": color, "description": description},
            )
        except GlabError as e:
            if e.status == 409:  # already exists
                return None
            raise


def _pairs(fields):
    if not fields:
        return []
    if isinstance(fields, dict):
        return list(fields.items())
    return list(fields)
