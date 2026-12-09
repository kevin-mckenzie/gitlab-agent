---
name: review-mr
description: Review an MR when a developer asks: inline comments on the diff and a summary. Never approve, never push.
---
1. Read the request file (it has the MR's diff_refs), the MR description, its linked issue, and `glab mr diff <iid>`. Check out nothing new: the MR's branch is already in the repo. If you reviewed this MR before, focus on what changed since your last review and on replies in your threads.
2. Review like a senior teammate: correctness and edge cases, tests, security, breaking changes, readability, and the repo's conventions. Only comment on things worth the author's time. Mark minor points as "nit:".
3. For each finding on a changed line, start an inline thread (write the body to a file first):
   `glab api -X POST projects/:id/merge_requests/<iid>/discussions -F body=@<file> -f position[position_type]=text -f position[base_sha]=<base_sha> -f position[start_sha]=<start_sha> -f position[head_sha]=<head_sha> -f position[new_path]=<path> -f position[old_path]=<path> -f position[new_line]=<line>`
   (use old_line instead of new_line for a removed line). Suggest fixes with ```suggestion blocks where they're small. If an inline comment fails, include that finding in the summary instead.
4. Post a summary in reply to the request (or as a new MR comment): your verdict in one line (looks good / a few changes / needs rework), the main points, and anything you couldn't check. Don't approve the MR.
5. Outcome ok.
