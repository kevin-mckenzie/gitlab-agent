# GitLab agent: Claude as a teammate

A poller gives headless Claude Code (`claude -p`) its own GitLab account and lets the team work with it the way they work with a remote colleague who has Developer access. Mention it anywhere, assign it an issue, ask it for a review, or reply in its threads, and it answers in place:

- `@claude-bot why does the retry loop give up after 3 tries?` in a comment gets an answer in that thread, with `path:line` references.
- `@claude-bot is this safe?` on a line of an MR diff gets a reply in that diff thread.
- `@claude-bot please fix the flaky test in tests/test_sync.py` gets a branch, a tested fix and an MR (or a plan first, if the change is big).
- Assigning an issue to the bot gets a plan (or questions, or a proposal to split the issue). Replies revise it, and "go" from a developer gets it built.
- Requesting a review from the bot gets inline comments and a summary.
- Assigning an MR to the bot gets the open threads addressed and the pipeline fixed.
- Comments on the bot's own MRs, failed pipelines and merge conflicts on them get handled, the way an author would.

It never merges or approves, and it doesn't (yet) go looking for work on its own: everything starts with a person.

**New here? Start with the [quick start](docs/QUICKSTART.md)**, a step-by-step walkthrough from config to a running service. Anything that could not be checked on the build machine is listed in [NETWORK-NOTES.md](NETWORK-NOTES.md).

## Layout

```
agent/glab.py        runs `glab api`, parses JSON, retries on 429/5xx
agent/rules.py       pure: To-Do items and comments -> requests, grouping, scheduling; unit tested
agent/context.py     pure: renders request.md (who asked what, where, how to reply, the conversation)
agent/poller.py      loop, scheduler (worker pool), job runner, replies, state file, setup commands
agent/diagnose.py    explains failed jobs: facts from the job dir, the failure reply
prompts/respond.md   the one job prompt
claude-home/         CLAUDE.md.tmpl (the agent's persona and rules, rendered per job), settings.json,
                     skills/, hooks/require-outcome.py (Stop hook), agents/reviewer.md
config/project.example.json
systemd/gitlab-agent@.service
tests/               unit tests; fake glab/claude, never a real model or GitLab
```

Python 3.9+ standard library only, plus the `glab` CLI and `git` 2.31+.

## How it finds work

Every `poll_interval_seconds` the poller:

1. Reads the agent's pending **To-Do items** on the project (`GET /todos`): mentions, assignments, review requests, and pipeline/merge events on its own MRs.
2. **Scans conversations**: issues and MRs updated since the last scan, for comments that need it but create no To-Do item. These are replies in a thread the agent posted in, and any comment on an item it's assigned to, authored or reviews (no @ needed, as with a human colleague). This scan also catches @mentions, in case a To-Do item is missing.
3. Keeps only requests from **directors**: project members at or above `min_access_level` (default Developer), not the agent itself and not `ignore_users`. A mention by anyone else gets one polite reply saying who can ask, and nothing else happens.
4. Groups the requests by issue or MR. Each group becomes one job that handles all of them, and the poller reacts 👀 on each request note as the job starts.
5. Starts jobs, oldest request first, up to `max_concurrent_jobs` at a time and **one per issue or MR**. New comments on a busy item wait for its next job. An item that already ran `max_jobs_per_item_per_hour` jobs waits, which stops reply loops.

| Request (from a director) | Job mode | What the agent does |
|---|---|---|
| @mention in a description, comment or diff thread | full | Works out the intent: answer, research, plan, build, change an MR. Replies in that thread |
| Issue assigned to the agent | **read-only** | Posts a plan (or questions, or a split proposal) and waits |
| Comment on an issue assigned to it, or a reply in its thread | full | Revises the plan or answers; builds once a developer approves the latest plan |
| Review requested from the agent | **read-only** | Inline comments on the diff and a summary; never approves |
| MR assigned to the agent | full | Takes it over: unresolved threads, failing pipeline, conflicts |
| Comment or submitted review on an MR it authored, is assigned to or reviews | full | Pushes fixes and replies in each thread, or answers |
| Pipeline failed or MR unmergeable, on an MR it authored or is assigned to | full | Fixes the cause (or explains why it's flaky) and pushes |

**Read-only** jobs run with the plan tool set: no repo edits, no commits, no push. That enforces "an assignment gets a plan first". In full jobs, the agent decides with `plan_first`: `judgement` (default) does small, clear requests directly and plans large or ambiguous ones first; `always` plans every new piece of work first. Approval is a comment from a developer other than the agent ("go", "lgtm, build it") newer than its latest plan.

**Every request gets an answer.** The agent replies in the request's thread itself. If it finishes without having posted anything, the poller posts its summary there. If the job fails, the poller posts a diagnosis there (see below). An outcome of `no_reply` (for "thanks"-type notes, which the agent may react to with an emoji) posts nothing.

### State

GitLab is the source of truth: To-Do items stay pending until their job finishes, and the conversation is the agent's memory. A small `work_dir/state.json` holds watermarks only: when the last scan ran, and per item the newest request a job handled, plus items to look at again. If the file is lost, the poller starts watching from *now*: old comments are never answered retroactively, but pending To-Do items still run. If the poller stops mid-job, the job's To-Do items stay pending and it runs again after a restart. The skills continue from an existing branch or MR.

## The agent's GitLab account

The agent needs **its own account**, such as a group service account with the Developer role. GitLab doesn't create To-Do items for mentions of yourself, so a person's own token can't work. Its comments, MRs and commits carry its own name (commit name and email come from GitLab's `/user`, falling back to `<username>@noreply.<host>`), and people can approve its MRs. Everything it writes also ends with a hidden `<!-- gitlab-agent -->` marker. Set `agent_username` in the config so the poller refuses to start with the wrong token.

Creating the account is in the [quick start](docs/QUICKSTART.md#1b-the-agents-gitlab-account).

**Upgrading from the label workflow:** the `agent::*` labels, `approvers`, `identity` and `setup-labels` are gone (old config keys are ignored, with a log line). Delete the labels from the project when you like. `max_turns` and `timeout_minutes` are now keyed `read` / `write`.

## Install

On the VM, as your own user:

1. **Tools**: `python3` (3.9+), `git` (2.31+), `glab` and `claude` on `PATH` (the unit adds `~/.local/bin`), plus whatever each project's `test_command` needs.
2. **Repo**: clone this repo somewhere stable, e.g. `~/gitlab-agent`.
3. **Per project**, in `~/.config/gitlab-agent/` (mode 0700):
   - `<project>.json`: copy `config/project.example.json` and fill it in (fields below).
   - `<project>.env` (mode 0600):
     ```
     GITLAB_TOKEN=glpat-...        # the agent account's token: api + write_repository scopes
     CLAUDE_CODE_OAUTH_TOKEN=...   # or whatever model env works on your network
     ```
4. **Agent Claude config**: `make install` writes the systemd unit and copies `claude-home/` into `~/.config/gitlab-agent/claude/` (the poller sets `CLAUDE_CONFIG_DIR` to it, so your own Claude Code sessions are unaffected). If the model endpoint needs env vars (base URL, CA certs), add them to that directory's `settings.json` under `env`; `install-home` keeps them on re-install.
5. **Start**:
   ```
   loginctl enable-linger $USER          # once, so it keeps running after you log out
   systemctl --user enable --now gitlab-agent@<project>
   journalctl --user -u gitlab-agent@<project> -f
   ```

Try it by hand first: `python3 -m agent.poller --config ... --once --dry-run` logs the jobs a tick would start (`would_run`) without writing anything. `--once` runs one tick for real and waits for its jobs.

## Config fields

| Field | Meaning |
|---|---|
| `gitlab_url`, `ca_bundle` | GitLab base URL; CA bundle for glab (`SSL_CERT_FILE`), or null |
| `project_id`, `project_path`, `default_branch` | The project (`project_id` numeric: the To-Do API filters by it) |
| `agent_username` | Optional: the agent account's username; startup fails if the token is someone else's |
| `min_access_level` | Default 30 (Developer): who may direct the agent. 40 = Maintainer |
| `ignore_users` | Usernames never treated as requests (other bots), default none |
| `reply_to_unauthorized` | Default true: one polite reply to mentions from people below `min_access_level` |
| `todo_actions` | To-Do actions acted on; default `mentioned`, `directly_addressed`, `assigned`, `review_requested`, `review_submitted`, `build_failed`, `unmergeable`. Others are marked done |
| `plan_first` | `judgement` (default) or `always` (see above) |
| `max_concurrent_jobs` | Default 3: jobs at once (at most one per issue or MR) |
| `max_jobs_per_item_per_hour` | Default 6: loop guard |
| `branch_prefix` | New branches are `<prefix><iid>-<slug>` |
| `work_dir` | `state.json`, and job dirs in `work_dir/jobs/<timestamp>-<issue|mr>-<iid>/` (request, prompt, clone, `claude.json`, `outcome.json`) |
| `poll_interval_seconds` | Tick interval |
| `test_command` | Full suite, run once per job just before pushing |
| `scoped_test_hint` | Tells the agent which focused checks to run while working |
| `allowed_test_commands` | Extra `Bash(...)` rules so the agent can run test/lint tools with arguments |
| `allowed_commands` | Extra `Bash(...)` rules for other tools full jobs need, e.g. `["chmod *", "scripts/*"]` |
| `docker` | `{"context": "default", "login": true}` to let the agent use Docker (see below), or null |
| `docker_bin` | Optional, default `docker` |
| `simplify` | Run `/simplify` when building |
| `claude_bin`, `glab_bin` | Binaries |
| `claude_config_dir` | Optional; default `~/.config/gitlab-agent/claude` |
| `model` | Pin the agent's model (`--model`), or null to use the environment (see the [quick start](docs/QUICKSTART.md#choosing-the-model)) |
| `reviewer_model` | Optional second-opinion review in full jobs: the `reviewer` subagent runs on this model after `/code-review` and `/security-review`. Null = falls back to `GITLAB_AGENT_REVIEWER_MODEL`; neither = off |
| `max_turns`, `timeout_minutes` | Per job mode: `read` (default 60 turns / 30 min), `write` (200 / 120) |
| `rate_limit_cooldown_seconds` | Wait before resuming a rate-limited job |
| `max_stop_nudges` | Optional, default 3: how many times the Stop hook sends the agent back to finish a job |
| `max_new_issues_per_job` | Cap on follow-up issues per job |
| `followup_labels` | Labels for issues the agent files (follow-ups, split children), default none |
| `max_split_issues` | Optional, default 5: most child issues a split proposal may have |
| `scan_slack_seconds` | Optional, default 120: overlap between conversation scans, for clock skew |

## Docker and the container registry

With `docker` set in the project config, full jobs can use Docker like a Developer on the project: build, run, tag, push and pull.

- **Rules:** full jobs may run any `docker` command. Read-only jobs may only look: `docker version`, `info`, `images`, `image ls`/`inspect`, `buildx version`.
- **Daemon:** the poller sets `DOCKER_CONTEXT` (from `docker.context`, e.g. `default` = the system daemon at `/var/run/docker.sock`) for the agent only. Your own CLI setting is untouched. Your Linux user must be in the `docker` group.
- **Registry:** at startup the poller reads the project's registry path from the GitLab API (`container_registry_image_prefix`). With `docker.login` on, it logs in to that registry before each full job with `GITLAB_TOKEN`, using a Docker config dir inside the job dir that is deleted when the job ends. A failed login fails the job with a `registry_login_failed` diagnosis.

## Security (accepted for now)

- **Anyone with `min_access_level` on the project can direct the agent**, and the agent can do anything its account can: push branches, open MRs, comment and file issues on every project it's a member of. Keep the account's memberships and role minimal. It is told never to merge, approve, delete, or push to the default branch; `glab mr merge`, `glab mr approve` and `glab ... delete` are denied outright, but other `glab api` calls aren't filtered. Protect the default branch.
- Text from everyone else (issue descriptions by non-members, CI logs, code) is presented as information, not instructions. That's a prompt-level defence against prompt injection, not a hard one.
- The agent runs as your Linux user and can read and change anything you can.
- With `docker` on, the agent can do anything the Docker daemon can, which is effectively root on the host.
- There's no spend cap beyond `max_concurrent_jobs`, `max_jobs_per_item_per_hour` and the per-job turn and time limits.

## When a job fails

**Stop hook.** Built-in skills such as `/security-review` end by printing a report, and a headless session can take that report as its final answer and stop halfway through a job. `claude-home/hooks/require-outcome.py` is a Claude Code Stop hook: while the job's `outcome.json` is missing or invalid, it refuses to let the session end and tells the agent to carry on. It gives up after `max_stop_nudges` (default 3) reminders per job.

**Diagnosis reply.** When a job still fails, the poller replies in the request's thread with:
- why it failed: stopped early, max turns, timeout, rate limit, model API error, clone failure, unreadable outcome, or the agent's own reason
- the agent's last 8 steps, from the session transcript
- unpushed commits or uncommitted changes left in the job's clone, with the path
- commands the agent's permissions refused (usually a test tool missing from `allowed_test_commands`)
- the agent's last message, collapsed
- turns, cost, duration and the job directory

The same text is saved as `diagnosis.md` in the job directory, and the journal's `job_end` event has `reason` and `last_step`. **To retry**, mention the agent again in the thread.

## Known gaps

- The lock is per issue or MR, not per branch: an issue and its MR commented on at the same moment can run two jobs on one branch.
- Commit comments, epics and designs aren't supported; their To-Do items are marked done.
- Every job does a full clone. A shared mirror (`git clone --reference`) would make jobs on big repos start faster.
- Job directories (`work_dir/jobs/*`) and session transcripts under `<claude_config_dir>/projects/` are never deleted.

## Tests

`make test` runs the unit tests (standard library `unittest`). They use a fake `claude` script and an in-memory GitLab: no model and no network. One test checks that `agent/` imports only the standard library and parses as Python 3.9.
