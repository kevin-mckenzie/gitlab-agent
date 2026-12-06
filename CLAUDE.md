# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

- `make test` — all unit tests (`python3 -m unittest discover -s tests -t . -v`). No model, no network: tests use `tests/fixtures/fake_claude.py`, `fake_docker.py` and an in-memory `FakeGlab` (in `tests/test_poller.py`).
- Single test: `python3 -m unittest tests.test_rules.DecideTest.test_request_runs_plan -v` (run from the repo root).
- Dry run against a real project: `set -a; . ~/.config/gitlab-agent/<p>.env; set +a; python3 -m agent.poller --config ~/.config/gitlab-agent/<p>.json --once --dry-run`. Drop `--dry-run` to run one tick for real.
- Other subcommands: `python3 -m agent.poller --config ... setup-labels`, `python3 -m agent.poller install-home`. `make install` writes the systemd user unit and runs `install-home`.

## Hard constraints

- `agent/` must import only the standard library and parse as Python 3.9 — enforced by `StdlibOnlyTest` in `tests/test_poller.py`. No third-party packages, no 3.10+ syntax (`match`, `X | Y` types, etc.). The Stop hook (`claude-home/hooks/require-outcome.py`) is also stdlib-only.
- All GitLab access goes through the `glab` CLI (`agent/glab.py`, `glab api ...`), never an HTTP library. git auth uses `glab auth git-credential` injected via `GIT_CONFIG_COUNT/KEY_n/VALUE_n` env vars (`git_env` in `agent/poller.py`) so the user's own git config is untouched — this is why git 2.31+ is required.
- `# NOTE FOR NETWORK AGENT:` comments mark assumptions that couldn't be verified on the build machine; each one is mirrored in `NETWORK-NOTES.md`. Keep the two in sync when adding/removing such notes.

## Architecture

One poller process per project (`systemd/gitlab-agent@.service`, instance name selects `<name>.json` + `<name>.env` in `~/.config/gitlab-agent/`). GitLab labels and comments are the only state; there is no database.

- `agent/rules.py` — pure, I/O-free decision logic. `normalize()` shapes raw GitLab JSON; `decide(items, cfg)` returns at most one `Action` per tick (label fixes first, then priority feedback > implement > revise > plan, oldest first); `result_label()` maps a job outcome to the next `agent::` label; `recover()` resets items stuck in running labels at startup. Changes to workflow behaviour usually belong here and in `tests/test_rules.py`.
- `agent/poller.py` — the impure shell: `startup()` → `tick()` → `execute()` → `run_job()`. `run_job` creates `work_dir/jobs/<ts>-<kind>-<iid>/`, clones the repo, renders the prompt and system prompt, runs `claude -p` (resuming via `--resume` on rate limits), and reads `outcome.json`. Per-job tool permissions come from `allowed_tools()` (plan/revise are read-only; implement/feedback get write tools, test commands, optional docker). It sets `CLAUDE_CONFIG_DIR` to the agent's own config dir (`~/.config/gitlab-agent/claude`, populated from `claude-home/` by `install_home`, which merges rather than overwrites `settings.json`).
- `agent/glab.py` — thin `glab api` wrapper with retry on 429/5xx; parses paginated output.
- `agent/diagnose.py` — on failure, builds the `agent::blocked` comment from the job dir (reason, last transcript steps, unpushed work, denied commands). `format_comment` is pure.
- `prompts/<kind>.md` — per-job prompts, rendered with `string.Template` (`$VAR`). `claude-home/CLAUDE.md.tmpl` — the agent's appended system prompt, rendered with `{{VAR}}`. Both get values from `template_values()` in `poller.py`; add new placeholders there.
- `claude-home/skills/` hold the multi-step job procedures (plan-issue, implement-issue, split-issue, address-feedback, file-followup-issue). A plan job may post a `## Split proposal` instead of a plan; when that is approved, the implement job runs split-issue (files `agent::proposed` children, outcome `split`) and the poller labels the parent `agent::split`. The poller never parses which kind of plan was approved — the agent does; `claude-home/agents/reviewer.md` is the second-opinion reviewer, injected via `--agents` with `reviewer_model` pinned. Skills say "label it as CLAUDE.md says" rather than spelling out the label, because the label depends on the identity mode.
- Contract between poller and agent: the agent must write `outcome.json` in the job dir (`status`: ok / failed / needs_info / needs_replan / split, `summary`, `mr_iid` for implement ok, `issues` for split; `diagnose.read_outcome` and the hook both validate it). The Stop hook blocks session end until it exists, up to `max_stop_nudges`.

### Identity modes (important when touching comment/author logic)

`startup()` resolves `cfg["_identity"]` from the `identity` config field (`resolve_identity`): **shared** when the token's user is an approver (agent and human share an author), **separate** when the token is the agent's own account (e.g. a group service account). `rules.agent_user(cfg)` is the agent's username in separate mode and `None` in shared mode; rules functions take it as `agent_user`.

- Shared: agent writing is identified by content only — it starts with `AGENT COMMENT` and ends with `<!-- gitlab-agent -->` (`rules.agent_text`, `is_agent_text`). After each job, `label_agent_writing`/`label_followups` retro-label anything the token's user posted during the job window (compares against GitLab timestamps, so clock sync matters).
- Separate: a note is the agent's if its author is the agent's account or it carries the marker (`rules.is_agent_note`); the marker is still written but the visible prefix is not (`Glab.agent_prefix`); the safety net is skipped; `identity_env` sets the git author/committer to the account; `label_setter` ignores the agent's own label events so startup recovery re-adding `agent::approved` doesn't revert an approval.
- "New approver comment" = a note by an approver, not the agent's, newer than the agent's latest note.
