# GitLab agent (POC)

A poller watches one GitLab project and runs headless Claude Code (`claude -p`) for each step of an issue's life, so the team works only in GitLab:

1. Anyone labels an issue `agent::request`.
2. The agent posts a plan on the issue and waits (`agent::plan-review`). If the issue is too big or bundles unrelated requests, it proposes splitting it into smaller issues instead.
3. An approver sets `agent::approved`, or comments to get a revised plan.
4. The agent builds it on a branch, runs scoped tests, `/simplify`, `/code-review --fix`, `/security-review`, optionally a second-opinion review on a separate model (`reviewer_model`), then the full test suite once, opens an MR and requests review (`agent::in-review`).
5. You comment on the MR (the agent pushes fixes and replies in the threads) or merge it.

An approved split proposal becomes `agent::proposed` child issues linked to the original, which gets `agent::split`; you close it. Problems the agent notices along the way also become `agent::proposed` issues. Relabel one `agent::request` to have it picked up.

**New here? Start with the [quick start](docs/QUICKSTART.md)**, a step-by-step walkthrough from config to a running service.

Design doc: "GitLab agent POC: implementation plan". Anything that could not be checked on the build machine is listed in [NETWORK-NOTES.md](NETWORK-NOTES.md).

## Layout

```
agent/glab.py        runs `glab api`, parses JSON, retries on 429/5xx
agent/rules.py       pure decide(items, cfg) -> next action; unit tested
agent/poller.py      loop, job runner, label changes, startup recovery, setup commands
agent/diagnose.py    explains failed jobs: facts from the job dir, the blocked comment
prompts/             plan.md, revise.md, implement.md, feedback.md (one per job)
claude-home/         CLAUDE.md.tmpl (rendered per job), settings.json, skills/, hooks/require-outcome.py (Stop hook),
                     agents/reviewer.md (fallback)
config/project.example.json
systemd/gitlab-agent@.service
tests/               unit tests; fake glab/claude, never a real model or GitLab
```

Python 3.9+ standard library only, plus the `glab` CLI and `git` 2.31+.

## How it decides

Each agent issue or MR carries one `agent::` label: `proposed`, `request`, `planning`, `plan-review`, `approved`, `implementing`, `in-review`, `revising`, `blocked`, `split`. People set `request` and `approved`; the poller sets the rest. GitLab labels and comments are the only state.

Every `poll_interval_seconds` the poller picks at most one job (feedback > implement > revise > plan, oldest first) and runs it to completion:

| The poller sees | It does |
|---|---|
| issue `request` | `planning`, run **plan**, then `plan-review` |
| issue `plan-review` with a new approver comment | `planning`, run **revise**, then `plan-review` |
| issue `approved`, label set by an approver | `implementing`, run **implement**, then `in-review` on the issue and the MR |
| issue `approved`, label set by anyone else | back to `plan-review`, with a comment naming who can approve |
| MR `in-review` with a new approver comment | MR `revising`, run **feedback**, then `in-review` |
| implement reports `needs_replan` | `plan-review`, with the agent's explanation |
| the approved plan was a split proposal | implement files the child issues instead (`agent::proposed`, linked), then the issue gets `split` with a comment listing them; you close it |
| a job fails or times out | `blocked`, with a diagnosis comment (see below) |
| a job hits a rate limit | wait `rate_limit_cooldown_seconds`, resume the session; up to 5 tries |
| at startup, an item in `planning` / `implementing` / `revising` | set back to `request` / `approved` / `in-review` so it runs again |

### GitLab identity: the agent's own account, or yours

`GITLAB_TOKEN` decides who the agent is on GitLab. Two setups work:

- **The agent's own account (recommended)**: a group service account, or any user that isn't in `approvers`. Its comments, MRs and commits carry its own name, and approvers can approve its MRs (GitLab's "prevent author approval" stops you approving MRs your own token opened). Creating one is in the [quick start](docs/QUICKSTART.md#1b-the-agents-gitlab-account).
- **Your own account** (the fallback): your own personal access token, with you in `approvers`. The agent's comments then have the same author as yours.

The poller works out which one it has at startup, from the `identity` config field (default `auto`):

| `identity` | Mode |
|---|---|
| `auto` | **shared** if the token's user is in `approvers`, else **separate** |
| `shared` | always shared |
| `separate` | always separate; refuses to start if the token's user is an approver, since their comments couldn't be told from the agent's |

The `started` log line shows the result, e.g. `"user": "agent-bot", "identity": "separate"`.

**Separate mode.** Anything the token's user writes is the agent's. Its writing also ends with a hidden marker, `<!-- gitlab-agent -->`, so it can be recognised after a switch between modes, but it has no visible label. A **new approver comment** is a comment by someone in `approvers` that is newer than the agent's latest comment. MRs the agent opened, or that carry the marker, are handled. Commits are authored by the agent's account: the name, and the commit email (falling back to `<username>@noreply.<host>`), come from GitLab's `/user`.

**Shared mode.** Everything the agent or poller writes on GitLab (comments, thread replies, MR descriptions, follow-up issues) **starts with the line `AGENT COMMENT`** and ends with the marker:

- A **new approver comment** is a comment *without* either label, by someone in `approvers`, newer than the latest agent comment.
- Only MRs whose description carries the label are handled.
- Commits use your Linux user's git identity.
- Safety net: after each job the poller adds the missing parts of the label to anything your account posted *during* the job (comments on the item and its MR, the MR description, new `agent::proposed` issues). Comments from before the job started are never touched. Side effect: a comment *you* post on the same item while its job is running is labelled as the agent's and won't trigger anything; post it again after the job finishes. The VM's clock must be NTP-synced, since the job window is compared with GitLab's timestamps.

## Install

On the VM, as your own user:

1. **Tools**: `python3` (3.9+), `git` (2.31+), `glab` and `claude` on `PATH` (the unit adds `~/.local/bin`), plus whatever each project's `test_command` needs.
2. **Repo**: clone this repo somewhere stable, e.g. `~/gitlab-agent`.
3. **Per project**, in `~/.config/gitlab-agent/` (mode 0700):
   - `<project>.json`: copy `config/project.example.json` and fill it in (fields below).
   - `<project>.env` (mode 0600):
     ```
     GITLAB_TOKEN=glpat-...
     CLAUDE_CODE_OAUTH_TOKEN=...   # or whatever model env works on your network
     ```
     `GITLAB_TOKEN` is the agent's service account's token, or your own (see [GitLab identity](#gitlab-identity-the-agents-own-account-or-yours)). It needs the `api` and `write_repository` scopes and at least the Developer role on the project.
4. **Labels**: `set -a; . ~/.config/gitlab-agent/<project>.env; set +a; python3 -m agent.poller --config ~/.config/gitlab-agent/<project>.json setup-labels`. Re-run it after an upgrade that adds a label (such as `agent::split`); labels that already exist are skipped.
5. **Agent Claude config**: `make install` writes the systemd unit and copies `claude-home/` into `~/.config/gitlab-agent/claude/` (the poller sets `CLAUDE_CONFIG_DIR` to it, so your own Claude Code sessions are unaffected). If the model endpoint needs env vars (base URL, CA certs), add them to that directory's `settings.json` under `env`; `install-home` keeps them on re-install. The directory starts without a login: use a token in the `.env` (`claude setup-token`) or run `CLAUDE_CONFIG_DIR=~/.config/gitlab-agent/claude claude` once and `/login`.
6. **Start**:
   ```
   loginctl enable-linger $USER          # once, so it keeps running after you log out
   systemctl --user enable --now gitlab-agent@<project>
   journalctl --user -u gitlab-agent@<project> -f
   ```

Try it by hand first: `python3 -m agent.poller --config ... --once --dry-run` prints the action a tick would take; `--once` runs one tick for real.

## Config fields

| Field | Meaning |
|---|---|
| `gitlab_url`, `ca_bundle` | GitLab base URL; CA bundle for glab (`SSL_CERT_FILE`), or null |
| `project_id`, `project_path`, `default_branch` | The project |
| `approvers` | Usernames whose comments and `approved` labels count |
| `identity` | `auto` (default), `shared` or `separate`: whether the token is an approver's own or the agent's (see [GitLab identity](#gitlab-identity-the-agents-own-account-or-yours)) |
| `branch_prefix` | Agent branches are `<prefix><iid>-<slug>` |
| `work_dir` | Job dirs go in `work_dir/jobs/<timestamp>-<kind>-<iid>/` (prompt, clone, `claude.json`, `outcome.json`) |
| `poll_interval_seconds` | Tick interval |
| `test_command` | Full suite, run once per job just before pushing |
| `scoped_test_hint` | Tells the agent which focused checks to run while working |
| `allowed_test_commands` | Extra `Bash(...)` rules so the agent can run test/lint tools with arguments |
| `allowed_commands` | Extra `Bash(...)` rules for other tools implement/feedback jobs need, e.g. `["chmod *", "scripts/*"]` |
| `docker` | `{"context": "default", "login": true}` to let the agent use Docker (see below), or null |
| `docker_bin` | Optional, default `docker` |
| `simplify` | Run `/simplify` during implement |
| `claude_bin`, `glab_bin` | Binaries |
| `claude_config_dir` | Optional; default `~/.config/gitlab-agent/claude` |
| `model` | Pin the agent's model (`--model`), or null to use the environment (see the [quick start](docs/QUICKSTART.md#choosing-the-model)) |
| `reviewer_model` | Optional second-opinion review: the `reviewer` subagent runs on this model after `/code-review` and `/security-review` in implement and feedback jobs. Null = falls back to `GITLAB_AGENT_REVIEWER_MODEL`; neither = off |
| `max_turns`, `timeout_minutes` | Per job: `plan` (also used by revise), `implement`, `feedback` |
| `rate_limit_cooldown_seconds` | Wait before resuming a rate-limited job |
| `max_stop_nudges` | Optional, default 3: how many times the Stop hook sends the agent back to finish a job |
| `max_new_issues_per_job` | Cap on follow-up issues per job |
| `max_split_issues` | Optional, default 5: most child issues a split proposal may have |

## Docker and the container registry

With `docker` set in the project config, agents can use Docker like a Developer on the project: build, run, tag, push and pull.

- **Rules:** implement and feedback jobs may run any `docker` command. Plan and revise jobs may only look: `docker version`, `info`, `images`, `image ls`/`inspect`, `buildx version`.
- **Daemon:** the poller sets `DOCKER_CONTEXT` (from `docker.context`, e.g. `default` = the system daemon at `/var/run/docker.sock`) for the agent only. Your own CLI setting is untouched. Your Linux user must be in the `docker` group.
- **Registry:** at startup the poller reads the project's registry path from the GitLab API (`container_registry_image_prefix`, e.g. `registry.gitlab.com/group/project`). With `docker.login` on, it logs in to that registry before each job with `GITLAB_TOKEN`, using a Docker config dir inside the job dir. That dir is deleted when the job ends, so the token never lands in `~/.docker/config.json`. The agent is told the image path and that it's logged in. A failed login blocks the job with a `registry_login_failed` diagnosis.

## Security (accepted for the POC)

- The agent holds `GITLAB_TOKEN` through glab, so it can do anything that token's user can do. With your own token, that means everything you can do, on every project you can reach. A service account limits it to the projects it's a member of, at the role you gave it.
- The agent runs as your Linux user and can read and change anything you can.
- With `docker` on, the agent can do anything the Docker daemon can, which is effectively root on the host (for example, a container that mounts `/`).
- There's no spend cap, and anyone with project access can request a plan.

## When a job fails

**Stop hook.** Built-in skills such as `/security-review` end by printing a report, and a headless session can take that report as its final answer and stop halfway through a job. `claude-home/hooks/require-outcome.py` is a Claude Code Stop hook (installed into the agent's config dir by `install-home`): while the job's `outcome.json` is missing or invalid, it refuses to let the session end and tells the agent to carry on from its next step. It gives up after `max_stop_nudges` (default 3) reminders per job.

**Diagnosis comment.** When a job still fails, the poller labels the item `agent::blocked` and posts a comment that says:
- why it failed: stopped early, max turns, timeout, rate limit, model API error, clone failure, unreadable outcome, or the agent's own reason
- the agent's last 8 steps, from the session transcript
- unpushed commits or uncommitted changes left in the job's clone, with the path
- commands the agent's permissions refused (usually a test tool missing from `allowed_test_commands`)
- the agent's last message, collapsed
- how to retry, plus turns, cost, duration and the job directory

The same text is saved as `diagnosis.md` in the job directory, and the journal's `job_end` event has `reason` and `last_step`.

**Retrying.**
- Plan or revise failed: set `agent::request`.
- Implement failed: set `agent::approved` to rebuild from the same plan, or `agent::request` to start over with a new plan.
- Feedback failed: set `agent::in-review` on the MR; your next comment triggers the agent again.

## Tests

`make test` runs the unit tests (standard library `unittest`). They use a fake `claude` script and an in-memory GitLab: no model and no network. One test checks that `agent/` imports only the standard library and parses as Python 3.9.
