---
name: address-feedback
description: Address an approver's MR comments, push fixes, reply in threads.
---
1. `glab mr view <iid> --comments`, and the discussions API for thread ids. Act on approver comments newer than your last comment (CLAUDE.md says how to tell yours apart); others are context.
2. Make the changes as new commits and run the scoped tests. Then run /code-review --fix on the new changes (its report is not the end of your job). If your prompt says the second-opinion review is on, also ask the reviewer subagent to review the new changes and fix the in-scope findings. Then run the full suite once (the full test command is in your prompt), then `git push`.
3. Reply in each thread (glab api, as in CLAUDE.md) with what changed (commit sha) or why not, labelled as CLAUDE.md says. Don't resolve threads.
4. Outcome ok.
