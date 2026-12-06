#!/usr/bin/env python3
"""Stands in for `claude -p` in tests. Never calls a model.

FAKE_MODE picks the behaviour; every call is appended to $AGENT_JOB_DIR/calls.jsonl.
"""
import json
import os
import sys
import time

job = os.environ["AGENT_JOB_DIR"]
mode = os.environ.get("FAKE_MODE", "ok")
argv = sys.argv[1:]
resumed = "--resume" in argv
with open(os.path.join(job, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"argv": argv, "cwd": os.getcwd(),
                        "DOCKER_CONFIG": os.environ.get("DOCKER_CONFIG"),
                        "DOCKER_CONTEXT": os.environ.get("DOCKER_CONTEXT"),
                        "docker_config_exists": bool(os.environ.get("DOCKER_CONFIG"))
                        and os.path.isdir(os.environ["DOCKER_CONFIG"])}) + "\n")


def outcome(data):
    with open(os.path.join(job, "outcome.json"), "w") as f:
        json.dump(data, f)


def result(is_error=False, text="done"):
    print(json.dumps({"type": "result", "subtype": "error" if is_error else "success",
                      "is_error": is_error, "result": text, "session_id": "sess-1",
                      "num_turns": 3, "total_cost_usd": 0.01}))


if mode == "ok":
    outcome({"status": "ok", "summary": "fine", "mr_iid": 4})
    result()
elif mode == "none":
    result()
elif mode == "invalid":
    with open(os.path.join(job, "outcome.json"), "w") as f:
        f.write("{not json")
    result()
elif mode == "sleep":
    time.sleep(30)
elif mode == "ratelimit_then_ok":
    if resumed:
        outcome({"status": "ok", "summary": "resumed"})
        result()
    else:
        result(is_error=True, text="API Error: 429 rate_limit_error")
        sys.exit(1)
elif mode == "ratelimit_always":
    result(is_error=True, text="Rate limit reached")
    sys.exit(1)
