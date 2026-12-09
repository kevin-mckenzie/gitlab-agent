# Notes for the network agent

The label-driven version was built and run end to end on a dev machine against a gitlab.com sandbox project (Free tier) with Claude Code 2.1.337, glab 1.135.0, git 2.43, Python 3.12, on Ubuntu 24.04. Check the items below on the air-gapped network, then try a sandbox project before any real one. Every `NOTE FOR NETWORK AGENT:` comment in the code is listed here.

**The teammate (mention-driven) version has not run live yet: it is unit tested only.** Everything under "To-Do items and conversations" below is unchecked; try it on a sandbox project first.

Legend: ✅ checked on the dev machine (re-check if versions differ) · ☐ not checkable here.

## GitLab API
- ☐ `reviewer_ids` / `glab mr create --reviewer` (Free allows one reviewer).
- ☐ Issue links for split proposals: `POST projects/:id/issues/:iid/links` with `link_type=relates_to` (any tier) and `blocks` (Premium). Never run live.

## To-Do items and conversations (teammate mode; none of this has run live)
- ☐ A service account gets To-Do items (`GET /todos?project_id=<id>&state=pending`) for @mentions, `directly_addressed`, issue and MR assignment, review requests, and `build_failed` / `unmergeable` / `review_submitted` on its own MRs. If it gets none for mentions, the conversation scan's `@<agent>` fallback still finds them (one tick later, without the To-Do). (`agent/glab.py`, `todos`)
- ☐ A To-Do item's `target_url` ends with `#note_<id>` for a note mention and has no anchor for a description mention; `target_type` is `Issue` / `MergeRequest`; `target.iid` is set. (`agent/rules.py`, `NOTE_ANCHOR`)
- ☐ Several mentions on one item: one To-Do item each, or merged into one. Either works: a job handles every new request on its item.
- ☐ `review_submitted` exists as a To-Do action on the instance's version (newer GitLab); if not, comments on the agent's MRs still trigger through the scan.
- ☐ A new comment, including a diff-thread reply, bumps the item's `updated_at`, so `updated_after` finds it. (`agent/glab.py`, `list_updated`)
- ☐ `GET projects/:id/members/all/:user_id` returns inherited members with `access_level`, and 404 for non-members. (`agent/glab.py`, `access_level`)
- ☐ `POST .../notes/:note_id/award_emoji` works for issue notes, MR notes and MR diff notes, and what status an already-awarded emoji returns (400/404/409 are treated as fine). (`agent/glab.py`, `award_emoji`)
- ☐ `POST .../discussions/:id/notes` replies to an individual (non-thread) note, turning it into a thread.
- ☐ review-mr skill: inline comments with `glab api -X POST projects/:id/merge_requests/<iid>/discussions -f position[position_type]=text -f position[base_sha]=...` (nested `-f` fields), for added and removed lines.
- ☐ The MR list API omits `diff_refs` and `head_pipeline`; the poller re-reads the MR with `GET .../merge_requests/:iid` for those. Check `detailed_merge_status` is there.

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
- ☐ Read-only jobs get `Edit(//<job dir>/*)` (files directly in the job dir, not the clone under `repo/`): check that `*` doesn't match across `/`, and that the agent can still write `outcome.json` and drafts. (`agent/poller.py`, `allowed_tools`)
- ☐ `--disallowedTools` with `Bash(glab mr merge*)`-style rules, and that they win over the `Bash(glab *)` allow rule. (`agent/poller.py`, `DENY_TOOLS`)
- ✅ `--allowedTools` syntax as used: `Bash(glab *)` matches; file-write rules are `Edit(//<absolute path>/**)` (`Write(...)` rules did not grant writes). In the sandbox run, a command using `$(cat file)` and one prefixed with `cd <dir>;` were refused although each part matched an allowed rule, so CLAUDE.md tells the agent to pass text with `--description-file` / `-F body=@file` instead. (`agent/poller.py`, `allowed_tools`)
- ✅ In `-p` with `--permission-mode default`, tools not in `--allowedTools` are refused (read-only jobs can't edit the repo).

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
- ☐ One token for the agent account (`api` and `write_repository` scopes), `main` protected, approval rule set.

## Service account
Not checkable on the dev machine: gitlab.com Free has no group service accounts. Teammate mode needs one (or an ordinary user for the agent).
- ☐ Top-level group owners may create service accounts on the instance (Premium or higher, and an admin setting that lets group owners create them). Otherwise an admin creates the account.
- ☐ The token expiry policy for service-account tokens (max lifetime; whether `expires_at` may be omitted). Put a renewal reminder in the calendar.
- ☐ `GET /user` with the service account's token returns `id`, `username`, `name` and `email` or `commit_email`. Commits use them; failing that, `<username>@noreply.<host>`.
- ☐ People can @mention the service account (it shows in the mention autocomplete), assign it issues and MRs, and request its review.
- ☐ The service account (Developer) can push agent branches, push to other people's MR branches (not protected), open MRs with `--reviewer`, and create issues.
- ☐ `docker login` to the registry with the service account's token, and pushes with its role.
- ☐ Approvers can approve the bot's MRs under the instance's approval rules.

## Decisions made while building (not in the design doc)
- **Teammate mode replaced the label workflow.** The agent is directed by @mentions, assignments, review requests and replies, from project members at or above `min_access_level`. Labels, `approvers`, shared identity and its safety net are gone. The agent always has its own account (GitLab creates no To-Do items for self-mentions).
- **Two sources of work:** the To-Do list (explicit requests) and a scan of recently updated items (replies with no @, comments on items the agent owns, and a mention fallback). Deduplicated by note id; `state.json` keeps per-item watermarks so a request is handled once.
- **Read-only jobs** for issue assignments and review requests (the old plan tool set), so "assignment means plan first" holds regardless of what the model decides. Everything else runs with write tools; plan-first for big mentions is the model's judgement (`plan_first`).
- **The poller guarantees an answer**: if the agent posted nothing on the item, the poller replies with the outcome summary; a failure gets the diagnosis in the thread.
- **Concurrency**: a thread pool, one job per issue or MR. Jobs on an issue and its MR can still overlap (per-item lock, not per-branch).
- **Stop hook** (moved out of the design doc's Deferred list after a real failure): the agent stopped after `/security-review` printed its report, without pushing or writing outcome.json. See README "When a job fails".
- **Per-project values** can't live in the shared `CLAUDE_CONFIG_DIR`, so `claude-home/CLAUDE.md.tmpl` is rendered per job and passed with `--append-system-prompt`; skills refer to "the command in your prompt" or the request file.
- Thread replies use `glab api ... -F body=@file` (reads the reply from a file) rather than `-f body="..."`.

## Known gaps
- **Review skills aren't enforced.** The implement skill says to run `/simplify`, `/code-review --fix` and `/security-review`, but the agent sometimes skips them; on the sandbox it once called a change "config-only" and skipped all three. Nothing checks this. Possible fix: the poller (or the Stop hook) checks the transcript for the Skill calls before accepting `ok`.
- **Prompt injection is a prompt-level defence.** Only directors' notes are requests, and the request file says everything else is context, but a model can still be swayed by text in a description or CI log.
- **Only unit tested, never run live:** all of teammate mode, and resuming a session after a rate limit.
- **Small permission refusals.** Agents were refused things like `pip --version`, `pip list` and `sed -i` and worked around them. Tune each project's `allowed_commands` and `allowed_test_commands` after watching a few jobs (refused commands are listed in every failure reply and in `claude.json` `permission_denials`).
- **Docker is effectively root** on the VM for the agent, and nothing cleans up images, containers or build cache the agent creates.
- **Job directories are never deleted.** `work_dir/jobs/*` (clones, prompts, `claude.json`) and the agent's session transcripts under `<claude_config_dir>/projects/` grow without limit.
