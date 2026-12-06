# Quick start: put the agent on a project

This walks through onboarding one project from scratch, then running it as a service. The example project is `team/payments-api` (id `123`) on `https://gitlab.internal.example`, and the instance name is `payments-api`. Swap in your own values.

For the reasons behind each step and every config field, see the [README](../README.md).

## 0. One-time setup on the VM

```bash
git clone git@github.com:kevin-mckenzie/gitlab-agent.git ~/gitlab-agent
cd ~/gitlab-agent
make test                                   # unit tests; no model, no network

python3 --version   # 3.9+
git --version       # 2.31+
glab --version
claude --version

mkdir -m 700 -p ~/.config/gitlab-agent
```

## 1. Project config

```bash
cp config/project.example.json ~/.config/gitlab-agent/payments-api.json
```

Edit it. These fields are required; the poller exits with `config ... is missing: ...` without them: `gitlab_url`, `project_id`, `project_path`, `default_branch`, `approvers`, `work_dir`, `test_command`. Everything else has a default.

```json
{
  "gitlab_url": "https://gitlab.internal.example",
  "ca_bundle": "/etc/pki/tls/certs/ca-bundle.crt",
  "project_id": 123,
  "project_path": "team/payments-api",
  "default_branch": "main",
  "approvers": ["your.username", "teammate.username"],
  "branch_prefix": "agent/",
  "work_dir": "~/gitlab-agent/work/payments-api",
  "poll_interval_seconds": 60,
  "test_command": "make test",
  "scoped_test_hint": "pytest the test files for the modules you changed",
  "allowed_test_commands": ["pytest *", "ruff *"],
  "docker": null
}
```

Tips:
- `approvers` are GitLab usernames. Only their comments and their `agent::approved` labels count.
- `allowed_test_commands` must cover every tool the agent needs to run tests and lint. If it's missing one, the job's diagnosis lists the refused commands.
- `docker`: leave it `null` unless the agent needs Docker (to build images, run containers, or push to the project's registry). To turn it on, use an object:
  ```json
  "docker": {"context": "default", "login": true}
  ```
  - `context`: the Docker context the agent's `docker` commands use (`DOCKER_CONTEXT`). `default` is the system daemon at `/var/run/docker.sock`. If you leave it out, the agent uses whatever context your own Docker CLI uses.
  - `login`: default `true`. Before each job, the poller logs in to the project's container registry with `GITLAB_TOKEN`, using a throwaway Docker config dir inside the job dir, so the token never goes into `~/.docker/config.json`. Set it to `false` if the agent doesn't need the registry.
  - Your Linux user must be in the `docker` group. To use a different binary, set `docker_bin` at the top level of the config (default `docker`).
  - With Docker on, the agent can effectively get root on the host. See the README's security notes.

## 2. Secrets

Create `~/.config/gitlab-agent/payments-api.env`:

```
GITLAB_TOKEN=glpat-...            # scopes: api, write_repository
CLAUDE_CODE_OAUTH_TOKEN=...       # from `claude setup-token`
```

```bash
chmod 600 ~/.config/gitlab-agent/payments-api.env
```

## Choosing the model

**The agent's model.** The first of these that is set wins:

1. `model` in the project config. The poller passes it as `claude --model`.
2. `ANTHROPIC_MODEL` in the project's `.env`.
3. `"model"` in `~/.config/gitlab-agent/claude/settings.json`. Use this to pick one model for every project.
4. Your account's default.

Your own `~/.claude/settings.json` is not used, because the agent has its own config dir. The service reads only the `.env` file, not your shell profile. When you test by hand, your exported shell variables count too.

**Second-opinion reviewer (optional).** Set `reviewer_model` in the config, or `GITLAB_AGENT_REVIEWER_MODEL=...` in the `.env` (the config wins). When either is set, implement and feedback jobs run the built-in `/code-review` and `/security-review` as usual (on the agent's model), then ask the `reviewer` subagent, running on this model, for a second review and fix what it finds. When neither is set, there is no second review.

The poller's `started` log line shows what's in effect, e.g. `"model": "not pinned", "reviewer_model": "claude-opus-5-5"`.

## 3. Install the unit and the agent's Claude config

```bash
make install
```

This writes `~/.config/systemd/user/gitlab-agent@.service` (pointing at this checkout) and copies `claude-home/` into `~/.config/gitlab-agent/claude/` (settings, skills, the fallback reviewer and the Stop hook):

```
{"ts": "...", "event": "installed_home", "dest": "/home/you/.config/gitlab-agent/claude"}
```

If the model endpoint needs env vars (base URL, CA certs), add them under `env` in `~/.config/gitlab-agent/claude/settings.json`. Re-running `make install` keeps them.

## 4. Create the labels in the project

```bash
set -a; . ~/.config/gitlab-agent/payments-api.env; set +a
CFG=~/.config/gitlab-agent/payments-api.json

python3 -m agent.poller --config $CFG setup-labels
```

```
{"ts": "...", "event": "label", "name": "agent::proposed"}
{"ts": "...", "event": "label", "name": "agent::request"}
...                                   (9 labels, ending with agent::blocked)
```

## 5. Try it by hand

In the same shell (env loaded), do a dry run. It reads GitLab but changes nothing:

```bash
python3 -m agent.poller --config $CFG --once --dry-run
```

```
{"ts": "...", "event": "started", "user": "your.username", "project": "team/payments-api", "approvers": [...]}
{"ts": "...", "event": "idle"}
```

At startup the poller checks that each approver exists. If one doesn't, it exits with `approver 'x' is not a user on ...`.

Now label a small, low-risk issue (say #42) `agent::request` in GitLab and run the dry run again:

```
{"ts": "...", "event": "action", "kind": "plan", "item_kind": "issue", "iid": 42, "dry_run": true}
```

Run one tick for real. This runs the plan job:

```bash
python3 -m agent.poller --config $CFG --once
```

```
{"ts": "...", "event": "job_start", "kind": "plan", "target": "issue", "iid": 42}
{"ts": "...", "event": "claude_run", "kind": "plan", "attempt": 1, "returncode": 0, "num_turns": ..., "cost_usd": ...}
{"ts": "...", "event": "job_end", "kind": "plan", "iid": 42, "status": "ok", "label": "plan-review",
 "job_dir": "/home/you/gitlab-agent/work/payments-api/jobs/<timestamp>-plan-42", ...}
```

Issue #42 now has a plan comment that starts with `AGENT COMMENT`, and it's labelled `agent::plan-review`. The job directory has the prompt, the Claude output and `outcome.json`, which is useful if something looks off.

## 6. Run it as a service

```bash
loginctl enable-linger $USER                         # once, so it survives logout
systemctl --user enable --now gitlab-agent@payments-api
journalctl --user -u gitlab-agent@payments-api -f
```

The name after `@` picks the files: `gitlab-agent@payments-api` reads `payments-api.json` and `payments-api.env`. To add another project, create another pair of files and run `systemctl --user enable --now gitlab-agent@<name>`.

Stop or restart it with `systemctl --user stop|restart gitlab-agent@payments-api`. After a restart, items left mid-job (`planning`, `implementing`, `revising`) go back to the label that triggers them, so they run again.

## 7. Day to day (all in GitLab)

1. **Request:** anyone labels an issue `agent::request`. The agent posts a plan and sets `agent::plan-review`.
2. **Review the plan:** an approver comments to get a revised plan, or sets `agent::approved`.
3. **Implement:** the agent works on branch `agent/42-<slug>`. It runs scoped tests, `/simplify`, `/code-review --fix` and `/security-review`, then the full `test_command` once. It opens an MR and sets `agent::in-review` on the issue and the MR.
4. **Review the MR:** comment on it and the agent pushes fixes and replies in the threads. Or merge it.
5. **Follow-ups:** problems the agent notices become `agent::proposed` issues. Relabel one `agent::request` to have it picked up.

If a job fails, the item gets `agent::blocked` and a diagnosis comment (also saved as `diagnosis.md` in the job directory). To retry:

| Failed job | Set this label |
|---|---|
| plan / revise | `agent::request` on the issue |
| implement | `agent::approved` to rebuild from the same plan, or `agent::request` to re-plan |
| feedback | `agent::in-review` on the MR, then comment again |
