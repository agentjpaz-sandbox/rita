# Agents

An agent is a named role: one file that ties a purpose to triggers, skills, a model, a policy scope and a budget. Making a new specialist means writing a new file, not new code.

Definitions, their tests and headless runs are on `main` (partly done: see [status.md](../status.md)). Real signal, feedback and infra providers, channels and the console view are not built yet.

![From one file to a running headless agent](../diagrams/agents.svg)

## What a definition looks like

```toml
# agents/on-call.toml
[agent]
id = "on-call"
purpose = "Watch production signals, triage, page a human with evidence"
model = "alias:triage"        # the profile binds the alias to a real model

[triggers]
events = ["alert.fired", "deploy.finished"]

[skills]
use = ["logs", "k3s:read", "runbook"]

[policy]
scope = "read-only"
grants = ["infra:restart"]    # may ask for these; never holds them

[budget]
usd_per_day = 5
```

From this file rita generates what the agent runtime needs, for example a Claude Code subagent, and a test scenario stub.

## Two ways an agent runs

- **With you**, inside a Claude Code session, as a subagent.
- **Headless**, with no terminal attached. rita launches the agent runtime (Claude Code first) in non-interactive mode (in a kernel sandbox when the profile turns it on, see below), feeds it events, applies the same policy and budget, and reports through a channel. When it reaches something only a person can decide, it files a grant request.

## The first three

| Role | Triggered by | Produces | May not |
| --- | --- | --- | --- |
| On-call | A schedule; alert and deploy events | A triage note with evidence; a page to a human; a proposed fix as a draft pull request or a grant request | Change production without a grant; close its own incident |
| Improvement advisor | A daily or weekly schedule; new feedback | A ranked list of proposed improvements with the evidence for each | Change the product; see unmasked user data |
| Self-reviewer | A pull request leaving draft | Findings with quoted evidence, a signed receipt, a commit status | Approve a change written in its own context; merge |

How each stays honest:

- **On-call** can only stop when a condition is verified or the operator stops it. Fixes go through [grants](approvals.md).
- **Improvement advisor** only advises. What it reads is masked first, and a person decides what ships.
- **Self-reviewer** runs in a fresh context with read-only tools and does not see the author's reasoning. See [review and gate](review-and-gate.md).

## Making a new one

```sh
rita agent new billing-sre --from on-call     # copy a role and edit it
rita agent test billing-sre                   # run its scenarios against the fake model
rita agent start billing-sre --every 5m      # the daemon runs it headless on its triggers
rita agent status billing-sre                 # next run, last run, spend, open grant requests
rita agent runs billing-sre                   # findings and proposals, run by run
rita agent stop billing-sre
```

Headless runs work today with three backends: a scripted fake model (the default, used by the
tests), any command that speaks the run protocol, and headless Claude Code with rita's Claude Code
plugin loaded. Every run is a session: policy, audit, the meter and the definition's budget apply,
and a write on a production-tagged target becomes a grant request you answer with
`rita grant approve`. Details: `plugins/agents/README.md`. The `--target single|k3s` placement in
the design is not built: runs are local child processes of the daemon.

- A new agent inherits its parent's policy scope and can only narrow it, the same rule as [profiles](profiles-and-branches.md).
- A new data source (metrics, an error tracker, a read replica) is a `skill` plugin with read-only tools and a credential handle. Once added, any agent whose policy allows it can use it.
- Running agents will appear on the console's Activity page with their spend, last finding and open grant requests (not built: the console has no Activity page yet; use `rita agent status`).

## The sandbox for headless runs

rita's policy reads the commands an agent asks to run. A command that reaches its target
indirectly (`python3 -c 'open(...)'`, a path decoded at run time) can get past a rule that reads
text. The sandbox makes the kernel enforce the same intent for headless runs. Turn it on in the
profile:

```toml
[switches]
sandbox = "enforce"   # or "shadow" to see what it would do first; missing means off, with an alert

[config.sandbox]
read = ["/srv/datasets"]   # optional extra paths; each waits for `rita policy approve`
write = []
```

Under `enforce`, the `command` and `claude` backends run behind `rita sandbox` (Linux Landlock).
The agent can read system directories and its worktree (`rita agent start --workdir`, default the
directory you start it from), write its worktree and a private tmp, and nothing else: not rita's
home, not the operator token, not the rest of `$HOME`. `command` agents get no TCP at all; `claude`
agents can connect to port 443 and use `~/.claude`. Each run leaves one audit row with the ruleset
hash. `shadow` runs unconfined and records the ruleset it would have applied.

`enforce` needs Linux with Landlock ABI 4 (kernel 6.7 or newer). Without it, or off Linux, the run
refuses to start and says so. You can try the sandbox by hand:

```sh
rita sandbox --probe                         # what the kernel offers
rita sandbox --worktree . -- python3 script.py
```

What it does not do yet: limit the `claude` backend to particular hosts, cover UDP, hide other
processes (no PID namespace), or sandbox an interactive Claude Code session. Those are phase 2.
