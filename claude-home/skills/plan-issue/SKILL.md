---
name: plan-issue
description: Write or revise a plan for a GitLab issue and post it for approval. Read-only.
---
1. `glab issue view <iid> --comments`. Explore the code read-only until you can name the files involved.
2. If the issue is too unclear, post up to 5 numbered questions (first line `AGENT COMMENT`, last line the marker); outcome needs_info.
3. Otherwise post the plan as a comment: Goal (one sentence), Approach, Changes (file: what and why), Tests, Risks and questions, Out of scope, Size (S/M/L). Start with the `AGENT COMMENT` line. End with: "To approve, set agent::approved. To change it, comment." and then the marker line.
4. Revising: start with "Changes from the last version", one bullet per new approver comment (unmarked comments by an approver, newer than your last marked comment).
5. Outcome ok.
