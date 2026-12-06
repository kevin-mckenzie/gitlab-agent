---
name: file-followup-issue
description: File an issue for a real out-of-scope problem found while working. Never for nits.
---
1. `glab issue list --search "..."` for it. If it exists, comment there instead.
2. `glab issue create --label agent::proposed`, with a description whose first line is `AGENT COMMENT`, then "Found while working on #<iid>." then covers: Problem, Evidence (file:line), Suggested approach, Size; end with the marker line.
3. At most the per-job cap given in CLAUDE.md; list any extras in your outcome summary.
