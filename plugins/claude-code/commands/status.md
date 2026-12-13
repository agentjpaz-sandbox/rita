---
description: What rita has loaded (profile, plugins, switches), pending grants and today's spend. Read-only.
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/rita_cc.py status all)
disable-model-invocation: true
---
This is rita's read-only status, from `rita status --json`:

!`python3 ${CLAUDE_PLUGIN_ROOT}/scripts/rita_cc.py status all`

Show it to the user as it is. Do not run any `rita grant` command and do not offer to approve,
deny or revoke a grant: only the operator does that, in their own terminal. If a grant is
pending, say which grant the work is waiting on and why, so the operator can decide.
