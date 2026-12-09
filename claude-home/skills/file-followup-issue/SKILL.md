---
name: file-followup-issue
description: File an issue for a real out-of-scope problem found while working. Never for nits.
---
1. `glab issue list --search "..."` for it. If it exists, comment there instead.
2. `glab issue create` (see CLAUDE.md; don't assign anyone), with a description that starts "Found while working on #<iid>" (or !<iid>), then covers: Problem, Evidence (file:line), Suggested approach, Size.
3. At most the per-job cap given in CLAUDE.md; list any extras in your reply and outcome summary.
