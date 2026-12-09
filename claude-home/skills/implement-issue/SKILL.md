---
name: implement-issue
description: Build what a developer asked for (an approved plan or a small clear request), review it, and open an MR.
---
1. Check you may build it: either a developer other than you approved your latest plan (a comment newer than it), or a developer asked directly for a change small and clear enough not to need a plan (see CLAUDE.md). Otherwise use plan-issue instead. If the approved plan is a `## Split proposal`, use split-issue instead and stop after it: don't create a branch.
2. Work on the issue's branch from your prompt. If it already exists on origin (`git fetch origin <branch>`), continue from it; if an open MR for it exists (`glab mr list --source-branch <branch>`), update that MR instead of opening another. Otherwise create the branch from the default branch. Without an issue (a request on an MR or elsewhere), name a new branch with the branch prefix and a short slug.
3. Implement in small commits. If the plan turns out wrong in a way the developer would care about, stop without pushing, reply in the thread explaining why and what you'd do instead; outcome waiting.
4. Run only the tests that cover your change (the scoped-test hint is in your prompt) until they pass.
5. If your prompt says simplify is on, run the built-in /simplify skill, then the scoped tests again.
6. Run the built-in /code-review skill on your branch at high effort with --fix, then /security-review, and fix what they report that's in scope. If either skill isn't available, ask the reviewer subagent instead (at most two rounds). These skills end by printing a report; that is not the end of your job. If your prompt says the second-opinion review is on, then also ask the reviewer subagent to review the branch against the request and plan, fix the in-scope findings and run the scoped tests, and ask it at most once more. Continue with step 7.
7. Run the full suite once (the full test command is in your prompt). If it fails, fix the cause, re-run the failing tests, then run the full suite one more time. If it still fails, don't push: reply with the failures; outcome failed.
8. File out-of-scope findings with file-followup-issue.
9. `git push -u origin <branch>`, then `glab mr create` (see CLAUDE.md) with the person who asked as reviewer and yourself as assignee. Description: Summary, Changes, Testing (scoped runs and the full run), Self-review (what /simplify, /code-review, /security-review and, if it ran, the reviewer subagent changed or found, and anything deferred with reasons), and `Closes #<iid>` when there's an issue.
10. Reply in the request's thread: one or two lines and the MR link (!N). Outcome ok with mr_iid.
