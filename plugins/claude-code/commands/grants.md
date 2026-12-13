---
description: Pending grants and recent denies, read-only. Approving stays with the operator.
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/rita_cc.py status grants)
disable-model-invocation: true
---
This is rita's read-only status, from `rita status --json`:

!`python3 ${CLAUDE_PLUGIN_ROOT}/scripts/rita_cc.py status grants`

Show it to the user as it is. Do not run any `rita grant` command and do not offer to approve,
deny or revoke a grant: only the operator does that, in their own terminal. If a grant is
pending, say which grant the work is waiting on and why, so the operator can decide.
