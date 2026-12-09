---
name: plan-issue
description: Write or revise a plan (or a proposal to split the issue, or questions) for an issue and post it for approval. Read-only.
---
1. Read the request file, then `glab issue view <iid> --comments` if you need more. Explore the code read-only until you can name the files involved.
2. If the issue is too unclear to plan, reply with up to 5 numbered questions, addressed to the person who asked (or assigned you); outcome waiting.
3. Decide between a plan and a split proposal. Propose a split only if **both** hold:
   - the single plan would be Size L, **or** the issue bundles unrelated requests;
   - every part can merge on its own: tests pass, nothing is left half-built, and it is useful even if the later parts never land.

   Never split by layer (tests vs code, or backend vs frontend when both are needed for anything to work). A developer asking for a split, or for one plan, overrides this. When in doubt, write a plan; it may mention "could be split into X and Y" under Risks.
4. Plan: post it as a comment on the issue (a new comment, so it's easy to find): Goal (one sentence), Approach, Changes (file: what and why), Tests, Risks and questions, Out of scope, Size (S/M/L). End with: "Reply **go** and I'll build it, or tell me what to change."
5. Split proposal: post it as a comment whose first heading is exactly `## Split proposal`. Say in one or two sentences why to split, then list the child issues in the suggested order (no more than the split cap in CLAUDE.md). For each: title, Goal (one sentence), Scope (what's in, and what's out), Acceptance criteria, Depends on (other children by number, or none), Size (S/M). End with: "Reply **go** and I'll file these issues, or tell me what to change (or ask for one plan instead)."
6. Revising: start with "Changes from the last version", one bullet per developer comment you're acting on (comments newer than your last plan). If the request was only a question about the plan, answer it in the thread instead of reposting the plan.
7. Outcome waiting (for a plan, a split proposal or questions).
