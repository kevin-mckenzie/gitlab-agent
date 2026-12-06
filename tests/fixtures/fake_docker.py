#!/usr/bin/env python3
"""Stands in for the docker CLI in tests. Records each call in $AGENT_JOB_DIR/docker_calls.jsonl.
FAKE_DOCKER_RC sets the exit code (default 0)."""
import json
import os
import sys

stdin = sys.stdin.read()
rec = {"argv": sys.argv[1:], "stdin": stdin,
       "DOCKER_CONFIG": os.environ.get("DOCKER_CONFIG"), "DOCKER_CONTEXT": os.environ.get("DOCKER_CONTEXT")}
with open(os.path.join(os.environ["AGENT_JOB_DIR"], "docker_calls.jsonl"), "a") as f:
    f.write(json.dumps(rec) + "\n")
rc = int(os.environ.get("FAKE_DOCKER_RC", "0"))
if rc:
    print("Error response from daemon: Get \"https://registry.example/v2/\": unauthorized", file=sys.stderr)
else:
    print("Login Succeeded")
sys.exit(rc)
