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

Edit it. These fields are required; the poller exits with `config ... is missing: ...` without them: `gitlab_url`, `project_id`, `project_path`, `default_branch`, `work_dir`, `test_command`. Everything else has a default.

```json
{
  "gitlab_url": "https://gitlab.internal.example",
  "ca_bundle": "/etc/pki/tls/certs/ca-bundle.crt",
  "project_id": 123,
  "project_path": "team/payments-api",
  "default_branch": "main",
  "agent_username": "claude-bot",
  "min_access_level": 30,
  "max_concurrent_jobs": 3,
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
- `agent_username` is the agent account's username (step 1b). The poller refuses to start if `GITLAB_TOKEN` belongs to anyone else.
- `min_access_level` decides who can direct the agent: 30 = Developer (default), 40 = Maintainer. Anyone below it who mentions the agent gets a polite reply and nothing else.
- `project_id` must be the numeric id: the To-Do API filters by it.
- `allowed_test_commands` must cover every tool the agent needs to run tests and lint. If it's missing one, the job's diagnosis lists the refused commands.
- `docker`: leave it `null` unless the agent needs Docker (to build images, run containers, or push to the project's registry). To turn it on, use an object:
  ```json
  "docker": {"context": "default", "login": true}
  ```
  - `context`: the Docker context the agent's `docker` commands use (`DOCKER_CONTEXT`). `default` is the system daemon at `/var/run/docker.sock`. If you leave it out, the agent uses whatever context your own Docker CLI uses.
  - `login`: default `true`. Before each job, the poller logs in to the project's container registry with `GITLAB_TOKEN`, using a throwaway Docker config dir inside the job dir, so the token never goes into `~/.docker/config.json`. Set it to `false` if the agent doesn't need the registry.
  - Your Linux user must be in the `docker` group. To use a different binary, set `docker_bin` at the top level of the config (default `docker`).
  - With Docker on, the agent can effectively get root on the host. See the README's security notes.

## 1b. The agent's GitLab account

The agent needs its own account: its comments, MRs and commits are its own, people @mention it by its username, and you can approve its MRs. You need to be an Owner of the top-level group.

If service accounts aren't available, an admin can create an ordinary user for the agent instead; give it the Developer role the same way.

GitLab calls these **service accounts**. On a self-managed instance they need Premium or Ultimate, and an admin must allow top-level group owners to create them (see [NETWORK-NOTES](../NETWORK-NOTES.md)). In the UI, use the top-level group's **Settings → Service accounts**. With glab (your own token loaded, `GROUP` = the top-level group's id):

```bash
# 1. Create the account. Note the "id" and "username" it returns.
glab api -X POST groups/$GROUP/service_accounts -f name="Claude" -f username=claude-bot

# 2. Give it a token. The output's "token" goes into the .env below; it is shown only once.
glab api -X POST groups/$GROUP/service_accounts/<id>/personal_access_tokens \
  -f name=payments-api -f 'scopes[]=api' -f 'scopes[]=write_repository' -f expires_at=2027-12-01

# 3. Make it a Developer (access_level 30) on the group, or on just the project.
glab api -X POST groups/$GROUP/members -f user_id=<id> -f access_level=30
#   or: glab api -X POST projects/123/members -f user_id=<id> -f access_level=30
```

The username is what people type: with `claude-bot`, the team writes `@claude-bot`. Pick something short. A person's own token can't stand in: GitLab creates no To-Do items for mentions of yourself.

## 2. Secrets

Create `~/.config/gitlab-agent/payments-api.env`:

```
GITLAB_TOKEN=glpat-...            # the agent account's token; scopes: api, write_repository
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

**Second-opinion reviewer (optional).** Set `reviewer_model` in the config, or `GITLAB_AGENT_REVIEWER_MODEL=...` in the `.env` (the config wins). When either is set, full (write) jobs run the built-in `/code-review` and `/security-review` as usual (on the agent's model), then ask the `reviewer` subagent, running on this model, for a second review and fix what it finds. When neither is set, there is no second review.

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

## 4. Try it by hand

Load the env, then do a dry run. It reads GitLab but changes nothing:

```bash
set -a; . ~/.config/gitlab-agent/payments-api.env; set +a
CFG=~/.config/gitlab-agent/payments-api.json

python3 -m agent.poller --config $CFG --once --dry-run
```

```
{"ts": "...", "event": "started", "user": "claude-bot", "project": "team/payments-api", "min_role": "Developer", ...}
{"ts": "...", "event": "idle"}
```

Check that `user` is the agent's account. The first run starts watching from now: comments from before that are never answered, but pending To-Do items are.

Now, in GitLab, comment on a small issue (say #42): `@claude-bot what would it take to fix this?`. Run the dry run again:

```
{"ts": "...", "event": "would_run", "target": "issue:42", "mode": "write", "triggers": ["mention by you"], "todo_ids": [...]}
```

Run one tick for real. It starts the job and waits for it:

```bash
python3 -m agent.poller --config $CFG --once
```

```
{"ts": "...", "event": "job_start", "target": "issue:42", "mode": "write", "triggers": ["mention"], ...}
{"ts": "...", "event": "claude_run", "job": "<timestamp>-issue-42", "attempt": 1, "returncode": 0, "num_turns": ..., "cost_usd": ...}
{"ts": "...", "event": "job_end", "target": "issue:42", "status": "ok",
 "job_dir": "/home/you/gitlab-agent/work/payments-api/jobs/<timestamp>-issue-42", ...}
```

Your comment has a 👀 from the agent and a reply in its thread. The job directory has `request.md` (what the agent was told), the prompt, the Claude output and `outcome.json`, which is useful if something looks off.

## 5. Run it as a service

```bash
loginctl enable-linger $USER                         # once, so it survives logout
systemctl --user enable --now gitlab-agent@payments-api
journalctl --user -u gitlab-agent@payments-api -f
```

The name after `@` picks the files: `gitlab-agent@payments-api` reads `payments-api.json` and `payments-api.env`. To add another project, create another pair of files and run `systemctl --user enable --now gitlab-agent@<name>`.

Stop or restart it with `systemctl --user stop|restart gitlab-agent@payments-api`. Stopping kills running jobs. Their To-Do items stay pending, so they run again after the restart.

## 6. Day to day (all in GitLab)

Treat it like a remote teammate with Developer access:

- **Ask anything**: `@claude-bot how does auth refresh work?`, or on a line in an MR diff, `@claude-bot can this be null here?`. It answers in the thread.
- **Ask for a change**: `@claude-bot please add a --dry-run flag to the export command`. Small, clear requests get a branch (`agent/<iid>-<slug>`), tests, `/simplify`, `/code-review --fix`, `/security-review`, the full `test_command`, and an MR with you as reviewer. Big or unclear ones get a plan first; reply **go** to build it.
- **Assign it an issue**: it posts a plan, or questions, or a proposal to split the issue into smaller ones, and waits. Reply in the issue (no @ needed): answers and change requests get a revised plan, and "go" from any developer gets it built. An approved split files the child issues and links them; assign the agent any of those when you want them.
- **Request its review** on an MR: it leaves inline comments and a summary. It never approves.
- **Comment on its MRs** as you would on anyone's: it pushes fixes and replies in each thread (it doesn't resolve them). If its pipeline fails or the MR conflicts, it fixes that too.
- **Assign it an MR** to take it over: unresolved threads, pipeline, conflicts.

It merges nothing: you do. Problems it notices along the way become new issues (at most `max_new_issues_per_job` per job).

If a job fails, the agent replies in the thread with a diagnosis (also saved as `diagnosis.md` in the job directory). To retry, mention it again there.
