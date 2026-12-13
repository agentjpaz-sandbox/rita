# Plugins

A plugin is a directory with a manifest (`plugin.toml`) and a program. rita sends it an event as one line of JSON; it answers with one line of JSON. That is the whole contract, and it is the same for every kind.

This page is the overview. The manifest fields, the messages and the SDK calls are in the [plugins reference](../plugins.md).

## What a plugin can say

| Answer | Meaning |
| --- | --- |
| Nothing (`{}`) | No opinion |
| Deny, with a reason and a fix | Block this prompt or tool call |
| Deny, naming a grant | Pause and ask the operator |
| Context | Add some text for the agent to read |
| Route | Suggest a model (routers only) |

![JSON lines between the core and a plugin](../diagrams/wire-protocol.svg)

The core can also invoke a named action of a plugin, such as an infra plugin's `status`, and get a result or an error back.

A plugin can add a deny. It can never lift one.

## The manifest declares everything

The manifest says which events the plugin wants, which secrets, network and write access it needs, and what it costs (extra context tokens, model calls). rita refuses anything a plugin does that it did not declare, and compares declared cost with measured cost.

## Three ways to run

![Plugin tiers](../diagrams/plugin-tiers.svg)

| Tier | How it runs | Cost per event | Use it for |
| --- | --- | --- | --- |
| Built-in | Compiled into rita (Rust) | Microseconds | Checks on every prompt and tool call |
| Warm | A process rita keeps running | A few milliseconds | Routers; Python plugins that answer events |
| On demand | Started when needed, stopped when idle | A process start | Everything off the prompt path |

If a plugin crashes or is too slow, rita treats it as "no opinion" and carries on, unless the profile marks that plugin `required`. A required plugin that fails counts as a deny.

## Kinds

A kind is a label that fixes which events a plugin may see and what it may answer.

| Kind | In plain words | Examples | State |
| --- | --- | --- | --- |
| `adapter` | Translates one agent's hooks to rita events and back | Claude Code | Built |
| `guard` | Blocks a prompt or tool call, or adds advice | `permission-floor`, `gitguard`, `mask` | Built |
| `router` | Suggests which model should do the work | A cheapest-first router; a capacity-aware router | In progress (phase 3) |
| `loop` | Runs a staged workflow, one stage per run | The dev loop | In progress (phase 4) |
| `review` | Reviews a change and signs its findings | The layered review pipeline | In progress (phase 4) |
| `gate` | Decides whether a change may merge | The merge gate | In progress (phase 4) |
| `delegate` | Hands a bounded task to another model in a sandbox | A delegate to a second coding agent | In progress (phase 4) |
| `infra` | Manages machines and clusters through fixed verbs | `k3s`, `fly` | In progress (phase 5) |
| `channel` | Carries notices and asks to chat, outbound only | `slack`, `discord` | In progress (phase 6) |
| `learn` | Proposes small improvements from past sessions | The improve loop | In progress (phase 6) |
| `skill` | Instructions for an agent, plus optional tools | Runbooks, data sources | Planned |
| `app` | A small local web or tool service | A to-do list, a recap page | Planned |

"In progress" means work on a branch that has not reached `main`. One limit to know: a plugin's declared network and write access is shown but not yet enforced by a sandbox. [status.md](../status.md) is the authority.

## Writing one

```sh
rita plugin new guard foo      # add --lang rust for a built-in
rita test foo
```

See [developing](developing.md).
