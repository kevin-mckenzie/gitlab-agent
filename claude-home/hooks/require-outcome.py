#!/usr/bin/env python3
"""Claude Code Stop hook for the GitLab agent: don't let a job end without outcome.json.

Runs when the agent tries to end its session. If the job's outcome.json is missing or
invalid, it blocks the stop and tells the agent to carry on, up to max_stop_nudges times
per job (counted in $AGENT_JOB_DIR/stop_nudges). After that it lets the session end and
the poller reports the job as blocked with a diagnosis.

Standard library only. Outside an agent job (no AGENT_JOB_DIR) it does nothing.
"""
import json
import os
import sys

NEXT_STEPS = {
    "plan": "post the plan (or your questions) on the issue",
    "revise": "post the revised plan (or your questions) on the issue",
    "implement": "finish the implement-issue skill: run the full test suite, push the branch, "
                 "open the MR, file follow-ups (or, for a split proposal, finish the split-issue "
                 "skill: file and link the issues, comment on the parent)",
    "feedback": "finish the address-feedback skill: run the full test suite, push, reply in each thread",
}


def check(job_dir, job):
    """None if outcome.json is acceptable, else a description of the problem."""
    path = os.path.join(job_dir, "outcome.json")
    if not os.path.exists(path):
        return "%s does not exist" % path
    try:
        with open(path) as f:
            data = json.load(f)
    except ValueError as e:
        return "%s is not valid JSON (%s)" % (path, e)
    if not isinstance(data, dict):
        return "%s is not a JSON object" % path
    status = data.get("status")
    if status not in ("ok", "needs_info", "needs_replan", "split", "failed"):
        return "%s has status %r; it must be ok, needs_info, needs_replan, split or failed" % (path, status)
    if job.get("kind") == "implement" and status == "ok" and not data.get("mr_iid"):
        return "%s says ok but has no mr_iid" % path
    if status == "split":
        issues = data.get("issues")
        if not isinstance(issues, list) or not issues or not all(
                isinstance(i, int) and not isinstance(i, bool) for i in issues):
            return "%s says split but has no issues list (the new issue numbers)" % path
    return None


def main():
    job_dir = os.environ.get("AGENT_JOB_DIR")
    if not job_dir or not os.path.isdir(job_dir):
        return 0
    try:
        sys.stdin.read()  # hook input; not needed, but drain it
    except OSError:
        pass
    try:
        with open(os.path.join(job_dir, "job.json")) as f:
            job = json.load(f)
    except (OSError, ValueError):
        job = {}
    problem = check(job_dir, job)
    if problem is None:
        return 0
    counter = os.path.join(job_dir, "stop_nudges")
    try:
        with open(counter) as f:
            used = int(f.read().strip() or 0)
    except (OSError, ValueError):
        used = 0
    if used >= int(job.get("max_stop_nudges", 3)):
        return 0  # give up; the poller blocks the item and explains why
    with open(counter, "w") as f:
        f.write(str(used + 1))
    kind = job.get("kind", "")
    reason = (
        "Your job is not finished: %s. A skill's report (for example from /security-review "
        "or /code-review) is not the end of the job. Continue from the next step you haven't "
        "done yet (%s), and write the outcome file last. If you cannot finish, write it with "
        "status \"failed\" and a summary saying why."
        % (problem, NEXT_STEPS.get(kind, "the remaining steps in your prompt"))
    )
    print(json.dumps({"decision": "block", "reason": reason}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
