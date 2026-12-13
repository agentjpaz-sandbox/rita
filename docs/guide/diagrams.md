# Diagrams

Every diagram in one place. Each is an animated SVG that also reads as a still picture, follows your light or dark setting, and is meant to stop moving when your system asks for reduced motion.

## The big picture

![Ways in, the core and plugins](../diagrams/overview.svg)

Ways in, the core and plugins, with one request travelling through. See [concepts](concepts.md).

![The core loop](../diagrams/core-loop.svg)

The loop every piece of work follows, and the branch where a deny becomes an ask.

![Policy layers](../diagrams/layers.svg)

Core, profile, device: each layer can add rules, none can remove one. See [profiles and branches](profiles-and-branches.md).

## Using it

![From Claude Code to rita and back](../diagrams/claude-code-path.svg)

What happens when you type a prompt in Claude Code, and what happens if the daemon is down. See [Claude Code](claude-code.md).

![Grant flow](../diagrams/grant-flow.svg)

A grant: blocked, pending, approved, expired. See [approvals](approvals.md).

![Approving from chat](../diagrams/channel-approval.svg)

Approving a grant from Slack or Discord with a one-time code (planned).

## Plugins

![Plugin tiers](../diagrams/plugin-tiers.svg)

Built-in, warm and on-demand plugins, and what each costs per event. See [plugins](plugins.md).

![Wire protocol](../diagrams/wire-protocol.svg)

The JSON lines the core and a plugin exchange.

![Routing](../diagrams/routing.svg)

Two routers, one enforcing and one in shadow, and the decision record (planned).

![Metering and budget](../diagrams/metering-budget.svg)

One ledger for every model call, and a budget check that treats missing data as "stop". See [usage and dials](usage-and-dials.md).

## Doing the work

![Dev loop](../diagrams/dev-loop.svg)

The dev loop: one stage per run, and the exit code decides (planned). See [review and gate](review-and-gate.md).

![Review to merge](../diagrams/review-to-merge.svg)

Review, signed receipt, merge gate, commit status (planned).

![Agents](../diagrams/agents.svg)

One file becomes a running headless agent (planned). See [agents](agents.md).

![Learning and sharing](../diagrams/learn-share.svg)

From a finished session to a draft pull request (planned). See [learning and sharing](learning-and-sharing.md).

## Building and running it

![What each change costs](../diagrams/develop-fast.svg)

What you wait for after each kind of edit. See [developing](developing.md).


`main` and an organisation branch. See [profiles and branches](profiles-and-branches.md).

![Deploy modes](../diagrams/deploy-modes.svg)

Local, single machine, k3s, and how the console is reached. See [deploying](deploying.md).
