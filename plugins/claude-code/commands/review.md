---
description: Run rita's review pipeline on the working tree's diff (git diff HEAD); show findings and the receipt path
argument-hint: "[quick|full|hotfix]"
allowed-tools: Bash(python3 ${CLAUDE_PLUGIN_ROOT}/scripts/rita_cc.py review:*)
disable-model-invocation: true
---
rita's review plugin ran on `git diff HEAD` of this working tree (tier: $ARGUMENTS, default quick):

!`python3 ${CLAUDE_PLUGIN_ROOT}/scripts/rita_cc.py review $ARGUMENTS`

Show the result to the user: the verdict, each finding with its file and line, and the receipt
path. If it says FAKE MODEL, say so first and plainly: that verdict does not describe this diff.
Do not edit or re-sign the receipt, and do not claim the change is reviewed beyond what the
receipt says. If a finding is blocking, offer to fix it; do not fix anything unasked.
