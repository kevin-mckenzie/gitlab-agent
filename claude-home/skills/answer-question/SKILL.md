---
name: answer-question
description: Answer a question or do research for a developer, from the code, history and GitLab, and reply in the thread. Read-only.
---
1. Read the request file and the thread around the request. Make sure you know what's really being asked; if it's ambiguous, answer the most likely reading and say which one you took.
2. Find the answer in the repo (Read, Grep, `git log -S`, `git blame`, `git show`) and on GitLab (related issues and MRs, pipelines). For a diff thread, start from the file and line it's on. Don't guess: say what you checked and what you couldn't confirm.
3. Reply in the thread: the answer first, then the evidence (`path:line`, commits, !MRs, #issues). Keep it short; offer to go deeper or to make the change ("Want me to fix it?") rather than doing unasked work.
4. If the answer shows a real bug or a needed change nobody asked for, say so in the reply; file it with file-followup-issue only if the developer asks or it's clearly out of this thread's scope.
5. Outcome ok (or waiting if you asked a question back).
