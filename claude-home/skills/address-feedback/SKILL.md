---
name: address-feedback
description: Make the changes developers ask for on an MR (comments, a review, or an MR assigned to you), push them, and reply in each thread.
---
1. Read the request file. For an MR assigned to you or a submitted review, also list the unresolved threads: `glab api projects/:id/merge_requests/<iid>/discussions`. Act on what developers asked for; other comments are context. If the MR comes from a fork, you can't push: reply with suggestions (```suggestion blocks on diff threads) instead.
2. You're on the MR's source branch. Make the changes as new commits (never rewrite history on a branch you didn't create) and run the scoped tests. If a request is unclear or you disagree, say so in its thread instead of guessing.
3. Run /code-review --fix on the new changes (its report is not the end of your job). If your prompt says the second-opinion review is on, also ask the reviewer subagent to review the new changes and fix the in-scope findings. Then run the full suite once (the full test command is in your prompt), then `git push`.
4. Reply in each thread you acted on with what changed (commit sha) or why not. Don't resolve threads.
5. Outcome ok with mr_iid (or waiting if you asked a question and changed nothing).
