---
name: plan-issue
description: Write or revise a plan (or a proposal to split the issue) for a GitLab issue and post it for approval. Read-only.
---
1. `glab issue view <iid> --comments`. Explore the code read-only until you can name the files involved.
2. If the issue is too unclear, post up to 5 numbered questions, labelled as CLAUDE.md says; outcome needs_info.
3. Decide between a plan and a split proposal. Propose a split only if **both** hold:
   - the single plan would be Size L, **or** the issue bundles unrelated requests;
   - every part can merge on its own: tests pass, nothing is left half-built, and it is useful even if the later parts never land.

   Never split by layer (tests vs code, or backend vs frontend when both are needed for anything to work). An approver comment asking for a split, or for one plan, overrides this. When in doubt, write a plan; it may mention "could be split into X and Y" under Risks.
4. Plan: post it as a comment: Goal (one sentence), Approach, Changes (file: what and why), Tests, Risks and questions, Out of scope, Size (S/M/L). End with: "To approve, set agent::approved. To change it, comment." Label it as CLAUDE.md says (the label goes around all of this).
5. Split proposal: post it as a comment whose first heading is exactly `## Split proposal`. Say in one or two sentences why to split, then list the child issues in the suggested order (no more than the split cap in CLAUDE.md). For each: title, Goal (one sentence), Scope (what's in, and what's out), Acceptance criteria, Depends on (other children by number, or none), Size (S/M). End with: "To file these issues, set agent::approved. To change the split, or to get one plan instead, comment." Label it as CLAUDE.md says.
6. Revising: start with "Changes from the last version", one bullet per new approver comment (approver comments newer than your last comment).
7. Outcome ok (for a plan or a split proposal).
