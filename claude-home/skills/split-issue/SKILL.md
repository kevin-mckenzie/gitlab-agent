---
name: split-issue
description: File the child issues of an approved split proposal, link them to the parent, and report. No code changes.
---
1. Take the child issues from your latest `## Split proposal` comment, changed as the developer comments after it ask. Stay within the split cap from CLAUDE.md.
2. For each child, `glab issue list --search "..."` for an existing issue. If one already covers it, use that one and don't file a duplicate.
3. File each remaining child, in the suggested order, with `glab issue create` (see CLAUDE.md; don't assign anyone). The description starts "Split from #<parent iid>." and gives the child's Goal, Scope, Acceptance criteria, Depends on (as issue numbers, once they're known) and Size. Note each new issue number.
4. Link each child to the parent with `link_type=relates_to`. For each "depends on", link the earlier child to the later one with `link_type=blocks` (see the issue-link command in CLAUDE.md). If linking fails, carry on and say so in the parent comment.
5. Reply on the parent: the children in order (`#<iid> title`, and what each depends on), then "Assign me any of these when you want it planned. Close this issue when you're happy with the split."
6. Outcome: status "split", summary, and issues: the list of child issue numbers, including any existing ones you reused. Don't create a branch or an MR, and don't close anything.
