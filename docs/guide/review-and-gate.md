# Review and gate

How a change gets from an agent's edit to a merge without anyone taking the agent's word for it.

This is in progress on branches (phase 4) and not on `main` yet. Signed receipts already exist in the core (`rita audit receipt`). See [status.md](../status.md).

## The dev loop

![The dev loop as a state machine](../diagrams/dev-loop.svg)

The dev loop is a plugin that runs a piece of work through fixed stages: understand, spec, test first, implement, self-verify, review, ship, done.

- **One stage per run.** Each run does one stage and writes one row to a ledger, so a run can stop and resume.
- **The exit code is the truth.** rita runs the check itself. Exit 0 moves forward. Anything else goes back to implement, whatever the agent said. A claim the evidence does not support is recorded as unverified.
- **A check has four results** and only one advances: clean, failed, skipped, errored.
- **Every loop has an exit.** After a set number of failures the run escalates to a person instead of trying forever.
- **Test first means red first.** The test-first stage passes only when the new test ran and failed.

## Review, receipt, gate

![From a diff to a merge](../diagrams/review-to-merge.svg)

1. **Lenses.** Several narrow reviewers each look at the diff for one kind of problem, in isolation.
2. **Verifier.** A finding survives only if the verifier can quote the code it is about.
3. **Receipt.** The verdict is signed and bound to the exact commit that was reviewed.
4. **Gate.** The merge gate checks that the receipt is genuine and matches the head commit, then publishes a commit status on the forge (the code host, such as GitHub or Gitea).

A receipt that was altered, or one for an older commit, is rejected. Push one more commit and the review must run again.

## Who may not approve

The self-reviewer runs in a fresh context with read-only tools and does not see the author's reasoning. It may not approve a change written in its own context, and it may not merge. See [agents](agents.md).
