# Concepts

rita sits between you and an AI coding agent. The agent still does the work. rita decides what it may do, writes down what it did, and helps pick the model that does it.

This page covers five ideas: the core, plugins, profiles, grants and the loop. Terms are also in the [glossary](glossary.md).

## The core and the ways in

![Ways in, the core and plugins](../diagrams/overview.svg)

The **core** is one small Rust program. It does the things that must be fast or must be trusted:

- **Policy**: checks every prompt and tool call against rules. Rules can only deny.
- **Grants**: temporary exceptions that only a person can approve.
- **Audit**: an append-only record of every decision.
- **Meter**: counts what each model call and each plugin costs.
- **Secrets**: hands plugins a handle to a credential, never the value.

There are four **ways in**: Claude Code, the `rita` CLI, the console and headless agents. They all reach the same core, so the same rules apply to all of them.

## Plugins

Everything that is not in the core is a **plugin**: a directory with a manifest (`plugin.toml`) and a program that reads JSON on standard input and writes JSON back. A plugin can be written in any language.

A plugin runs in one of three ways, depending on how often it is called:

![Plugin tiers and what each costs per event](../diagrams/plugin-tiers.svg)

A plugin that is switched off has no process and adds nothing to a session. More in [plugins](plugins.md).

## Profiles and layers

A **profile** is a file that says which plugins are on, which rules apply and how strict the settings are. Profiles stack: the core's rules come first, then a profile, then settings for one device.

![Policy layers can only tighten](../diagrams/layers.svg)

Each layer can add rules. No layer can remove a rule from the layer above it. More in [profiles and branches](profiles-and-branches.md).

## Grants

Some rules name a **grant**. When an agent hits one of those rules, it is not simply refused: rita pauses the call and asks the operator (you).

![Blocked, pending, approved, expired](../diagrams/grant-flow.svg)

Only a person can approve, using an operator token the agent cannot read. A grant covers one session or a set time, 8 hours at most, and then ends on its own. More in [approvals](approvals.md).

## The loop

Every piece of work follows the same path:

![The core loop](../diagrams/core-loop.svg)

| Step | What happens | Built? |
| --- | --- | --- |
| Prompt | You, or a trigger, ask for something. rita first checks the run is safe to start | Built |
| Route | A router plugin suggests a model. It is a hint; if it fails, work continues | The record and a test router are built; real routers are planned (phase 3) |
| Policy | Each tool call is checked. A deny says how to fix it; a rule with a grant asks | Built |
| Act | The agent runs the tool | Built |
| Review | A separate reviewer checks the change and signs its findings | Planned (phase 4) |
| Gate | A check decides whether the change may merge | Planned (phase 4) |
| Record | The decision and the cost are written before the call returns | Built |
| Learn | Scrubbed results suggest small improvements, tested before they are kept | Planned (phase 6) |

Review, gate and learn are plugins. With none of them enabled the loop is prompt, policy, act, record. That shorter loop is what runs on `main` today.

## Routing

![A prompt, two routers and a decision record](../diagrams/routing.svg)

A router suggests which model should handle a prompt and returns a small decision record: the route, the reason, how confident it is. Routes are aliases such as `fast` or `deep`; a profile binds each alias to a real model. A new router starts in `shadow`: it is called and its answer is recorded, but not applied. The two routers in the picture are planned (phase 3). More in [usage and dials](usage-and-dials.md).

## Rules that hold everywhere

- A rule can deny. Nothing can quietly allow what a rule denied.
- A deny message names a fix that works.
- rita re-runs a check itself and reads the exit code. An agent saying "tests pass" is not recorded as a pass.
- Missing data means no. An unknown budget is not treated as budget left.
- A new feature starts `off`, then `shadow` (it runs and is recorded, but changes nothing), then `enforce`.

For the full design see [architecture](../architecture.md).
