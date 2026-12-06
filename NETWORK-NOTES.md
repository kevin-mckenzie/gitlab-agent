# Notes for the network agent

This was built and run end to end on a dev machine against a gitlab.com sandbox project (Free tier) with Claude Code 2.1.337, glab 1.135.0, git 2.43, Python 3.12, on Ubuntu 24.04. Check the items below on the air-gapped network, then try a sandbox project before any real one. Every `NOTE FOR NETWORK AGENT:` comment in the code is listed here.

Legend: ✅ checked on the dev machine (re-check if versions differ) · ☐ not checkable here.

## GitLab API
- ☐ The internal instance is Premium, so `agent::` labels are exclusive there. On the sandbox they weren't (Free tier); `set_label` removes the other `agent::` labels explicitly, so either works.
- ✅ `resource_label_events` (who set `agent::approved`) on gitlab.com. ☐ Same on the instance (`/help/api/resource_label_events`). (`agent/glab.py`)
- ☐ `reviewer_ids` / `glab mr create --reviewer` with more than one approver (Free allows one reviewer).
- ☐ The approval rule on `main` (Premium); it couldn't be set on the sandbox.
- ☐ Issue links for split proposals: `POST projects/:id/issues/:iid/links` with `link_type=relates_to` (any tier) and `blocks` (Premium). Never run live; the split flow (plan-issue split proposal, split-issue skill, `split` outcome) is unit tested only.

## glab
- ✅ glab 1.135.0 reports API errors on stderr as `glab: HTTP <status>`; the retry logic depends on this pattern. (`agent/glab.py`, `_STATUS_RE`)
- ✅ `glab api --paginate` output is parsed whether glab merges pages or prints one array per page.
- ✅ `GITLAB_HOST` + `GITLAB_TOKEN` env vars are enough; no `glab auth login` needed.
- ✅ `glab auth git-credential` works as git's credential helper with the token from the env (set through `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_n`/`GIT_CONFIG_VALUE_n`; the user's own git config is untouched).
- ☐ glab against your GitLab version: every command in CLAUDE.md's list, the `:id` placeholder inside the clone.
- ☐ TLS: the poller sets `SSL_CERT_FILE` from `ca_bundle`. If glab ignores it, use `glab config set ca_cert <path> --host <host>`. (`agent/glab.py`, `glab_env`)

## Claude Code (pin the version)
- ✅ `--output-format json` fields used: `is_error`, `result`, `subtype`, `session_id`, `num_turns`, `total_cost_usd`, `api_error`, `api_error_status`. A missing login shows as `is_error: true, api_error: "no_credential"`.
- ☐ How a real rate-limit error appears. The poller treats `api_error_status == 429`, or "rate limit"/"429"/"overloaded" in `result`/`api_error`/stderr, as a rate limit. (`agent/poller.py`, `is_rate_limited`)
- ☐ `--resume <session_id>` together with `-p` after a rate limit (unit tested with a fake claude only).
- ✅ The Stop hook in `~/.config/gitlab-agent/claude/settings.json` fires in `-p` mode, and its `{"decision": "block", "reason": ...}` output makes the session carry on (checked live: one nudge, then the agent wrote outcome.json). ☐ Re-check on the pinned version. (`claude-home/hooks/require-outcome.py`)
- ✅ Session transcripts are at `$CLAUDE_CONFIG_DIR/projects/<cwd slug>/<session_id>.jsonl`; failure comments read the last steps from there. ☐ Same layout on the pinned version. (`agent/diagnose.py`)
- ✅ Skills and agents load from `CLAUDE_CONFIG_DIR` in `-p` mode; the built-in `/code-review`, `/simplify` and `/security-review` skills are available headless; the subagent tool is named `Agent`.
- ✅ `--allowedTools` syntax as used: `Bash(glab *)` matches; file-write rules are `Edit(//<absolute path>/**)` (`Write(...)` rules did not grant writes). In the sandbox run, a command using `$(cat file)` and one prefixed with `cd <dir>;` were refused although each part matched an allowed rule, so CLAUDE.md tells the agent to pass text with `--description-file` / `-F body=@file` instead. (`agent/poller.py`, `allowed_tools`)
- ✅ In `-p` with `--permission-mode default`, tools not in `--allowedTools` are refused (plan jobs can't edit the repo).

## Docker and registry
- ✅ On the build machine: the agent's docker commands run against the system daemon via `DOCKER_CONTEXT=default`; the poller logs in to registry.gitlab.com with the owner's personal token (its `api` scope was enough) using a job-local `DOCKER_CONFIG`, deleted after the job. (`agent/poller.py`, `setup_docker`)
- ☐ The agent's Linux user is in the `docker` group, and the system daemon runs (`docker version` shows a Server). If the user's CLI defaults to another context (e.g. Docker Desktop's), `docker.context: "default"` in the project config overrides it for the agent.
- ☐ buildx/compose plugins are installed system-wide (`/usr/libexec/docker/cli-plugins`): the job-local `DOCKER_CONFIG` hides plugins under `~/.docker/cli-plugins`.
- ☐ The instance's registry: `glab api projects/<id>` shows `container_registry_image_prefix`; the registry is enabled for the project.
- ☐ Registry TLS with an internal CA: put the CA in `/etc/docker/certs.d/<registry host>/ca.crt` (daemon side).
- ☐ The token (personal or service account) can `docker login` to the registry (needs `read_registry`/`write_registry`, or `api`; check on the instance) and push with its Developer role.
- ☐ Base images the projects build from are reachable on the network (internal mirror or the instance registry).

## Model endpoint
- ☐ Copy the working model env into `~/.config/gitlab-agent/claude/settings.json` under `env` (or into the project `.env`); set `model` / `reviewer_model` in the project config if you want them pinned.
- ☐ `NODE_EXTRA_CA_CERTS` for Claude Code if the endpoint uses an internal CA.
- ☐ The env works with `CLAUDE_CONFIG_DIR` pointing at the agent's config directory (it starts without a login).

## Machine and account
- ☐ Python 3.9+ on the VM; `make test` passes there.
- ☐ git 2.31 or later; `loginctl enable-linger` allowed for your user.
- ☐ Each project's `test_command` runs on the VM, with its tools installed (the sandbox needed gcc, make, cppcheck, clang-tidy, ruff, pytest).
- ☐ One token per project (`api` and `write_repository` scopes), labels created (`setup-labels`), `main` protected, approval rule set.

## Service account (separate identity)
Not checkable on the dev machine: gitlab.com Free has no group service accounts. The separate mode is unit tested only.
- ☐ Top-level group owners may create service accounts on the instance (Premium or higher, and an admin setting that lets group owners create them). Otherwise an admin creates the account.
- ☐ The token expiry policy for service-account tokens (max lifetime; whether `expires_at` may be omitted). Put a renewal reminder in the calendar.
- ☐ `GET /user` with the service account's token returns `username`, `name` and `email` or `commit_email`. Commits use them; failing that, `<username>@noreply.<host>`.
- ☐ The service account (Developer) can push agent branches, open MRs with `--reviewer <approvers>`, create `agent::proposed` issues, and run `setup-labels`.
- ☐ `docker login` to the registry with the service account's token, and pushes with its role.
- ☐ Approvers can approve the bot's MRs under the instance's approval rules.

## Decisions made while building (not in the design doc)
- **Two identity modes** (`identity` in the config, default `auto`).
  - *Shared*: the token is an approver's own. Agent writing starts with the visible line `AGENT COMMENT` and ends with the hidden `<!-- gitlab-agent -->` marker, and a safety net labels anything the account posted during a job without them. This needs an NTP-synced clock on the VM.
  - *Separate*: the token is the agent's own account, such as a service account. The author identifies the agent's writing (the marker is still added), there is no safety net, and commits carry the account's name.
  - Both modes run the agent as the owner's Linux account. See the README's "GitLab identity" section.
- **Stop hook** (moved out of the design doc's Deferred list after a real failure): the agent stopped after `/security-review` printed its report, without pushing or writing outcome.json. See README "When a job fails".
- **Per-project values** (`{{APPROVERS}}`, test command, ...) can't live in the shared `CLAUDE_CONFIG_DIR`, so `claude-home/CLAUDE.md.tmpl` is rendered per job and passed with `--append-system-prompt`; skills refer to "the command in your prompt".
- **Plan jobs are read-only** by permission mode `default` (unlisted tools are denied in `-p`), with `Write(//<job_dir>/**)` allowed so they can write `outcome.json` and comment drafts. Implement/feedback use `acceptEdits`.
- `needs_info` from a plan job goes to `plan-review`; the approver's answer triggers a revise. An implement `ok` without `mr_iid` counts as failed.
- Thread replies use `glab api ... -F body=@file` (reads the reply from a file) rather than `-f body="..."`.

## Known gaps (not fixed in the POC)
- **Review skills aren't enforced.** The implement skill says to run `/simplify`, `/code-review --fix` and `/security-review`, but the agent sometimes skips them; on the sandbox it once called a change "config-only" and skipped all three. Nothing checks this. Possible fix: the poller (or the Stop hook) checks the transcript for the Skill calls before accepting `ok`.
- **A person's comment during a job is labelled as the agent's.** In shared identity mode the safety net labels anything the token's user posts on the item while its job runs, so such a comment won't trigger anything. Post it again after the job finishes. Doesn't happen in separate mode (the agent's own account).
- **Only unit tested, never run live:** reverting `agent::approved` set by a non-approver, ignoring non-approvers' comments (the sandbox had one account), and resuming a session after a rate limit.
- **Small permission refusals.** Agents were refused things like `pip --version`, `pip list` and `sed -i` and worked around them. Tune each project's `allowed_commands` and `allowed_test_commands` after watching a few jobs (refused commands are listed in every failure comment and in `claude.json` `permission_denials`).
- **Docker is effectively root** on the VM for the agent, and nothing cleans up images, containers or build cache the agent creates.
- **Job directories are never deleted.** `work_dir/jobs/*` (clones, prompts, `claude.json`) and the agent's session transcripts under `<claude_config_dir>/projects/` grow without limit.
