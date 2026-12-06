Use the implement-issue skill for issue #$IID on branch $BRANCH.

- Simplify: $SIMPLIFY.
- Second-opinion review by the reviewer subagent: $REVIEWER.
- Scoped tests: $SCOPED_TEST_HINT
- Full test command (run once, just before pushing): $TEST_COMMAND

When done, write $OUTCOME as JSON with fields: status ("ok", "needs_replan", "split" or "failed"), summary, mr_iid (number, required when status is ok), issues (list of issue numbers, required when status is split).
