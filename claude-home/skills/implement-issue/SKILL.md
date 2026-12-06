---
name: implement-issue
description: Implement an approved plan, simplify and review it, and open an MR.
---
1. Read the issue and the latest plan comment (your newest comment with a plan or a `## Split proposal`), plus any approver comments after it. If the latest one is a split proposal, use the split-issue skill instead, and stop after it: don't create a branch.
2. If the branch in your prompt already exists on origin, continue from it; otherwise create it from the default branch.
3. Implement in small commits. If the plan is wrong in a way an approver would care about, stop without pushing; outcome needs_replan, explaining why.
4. Run only the tests that cover your change (the scoped-test hint is in your prompt) until they pass.
5. If your prompt says simplify is on, run the built-in /simplify skill, then the scoped tests again.
6. Run the built-in /code-review skill on your branch at high effort with --fix, then /security-review, and fix what they report that's in scope. If either skill isn't available, ask the reviewer subagent instead (at most two rounds). These skills end by printing a report; that is not the end of your job. If your prompt says the second-opinion review is on, then also ask the reviewer subagent to review the branch against the issue and plan, fix the in-scope findings and run the scoped tests, and ask it at most once more. Continue with step 7.
7. Run the full suite once (the full test command is in your prompt). If it fails, fix the cause, re-run the failing tests, then run the full suite one more time. If it still fails, don't push: outcome failed, with the failures in summary.
8. File out-of-scope findings with file-followup-issue.
9. `git push -u origin <branch>`, then `glab mr create` (see CLAUDE.md) with the approvers as reviewers. Description, labelled as CLAUDE.md says: Summary, Changes, Testing (scoped runs and the full run), Agent self-review (what /simplify, /code-review, /security-review and, if it ran, the reviewer subagent changed or found, and anything deferred with reasons), `Closes #<iid>`.
10. Outcome ok with mr_iid.
