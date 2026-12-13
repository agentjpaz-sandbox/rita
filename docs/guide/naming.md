# Naming

## rita

The project is **rita**, said "rita". The name comes from the Sanskrit *ṛta*: the order that keeps everything running as it should, which is upheld but not owned.

| Reading | Style | What it says |
| --- | --- | --- |
| **R**oute, **I**nspect, **T**rust, **A**udit | Plain | The four jobs: pick the model, show what is loaded and what it costs, decide what is allowed, keep the record |
| **R**ITA **I**s **T**ethering **A**gents | Recursive | It holds agents on a line; it is not one |

- The command is `rita`.
- "Harness" is not used for the project. A harness is the layer below: the runtime that drives one model through one session, such as Claude Code.

## Plain names underneath

Every part has one short, plain name. That name is the only one used in code, config, logs, the API and the audit record.

| Name | What it is |
| --- | --- |
| `core` | The Rust program: events, policy, grants, audit, meter |
| `policy` | The deny-only rule engine |
| `router` | Whatever returns a routing decision |
| `console` | The web UI |
| `grant` | A scoped, time-boxed exception |
| `dial` | A named preset over config keys |
| `profile` | A bundle of plugins, policy and dials |
| `plugin` | Anything loaded through the plugin contract |
| `agent` | A role definition |
| `watch` | An always-on agent that monitors signals |
| `loop` | A staged workflow |
| `target` | A machine, cluster or cloud app |
| `channel` | A chat or notification transport |
| `audit` | The append-only record |
| `findings` | Shared lessons and proposals |
| `org` | An organisation module |
| `instance` | One operator's running copy |

## Name themes (planned)

A name theme is a display layer an operator can pick and switch at any time. It renames what a person reads and types (console labels, CLI subcommands, status lines), and nothing a machine reads.

- `rita theme use space` switches theme; `rita theme use plain` turns it off.
- `rita theme explain <word>` prints a word's plain name, origin and meaning.
- Plain subcommands always work beside themed ones.
- The first time a themed word appears, the plain name follows in brackets, for example "wyrd (audit)".
- A theme is per operator, set in their own local file. Shared documents use plain names only.

A few terms from the starter themes:

| Plain | Metaphysics | Outdoors | Space |
| --- | --- | --- | --- |
| `instance` | shanti | Camp | Orbiter |
| `policy` | geas | Patrol | Flight director |
| `router` | upaya | Scout | Navigator |
| `console` | akasha | Lodge | Mission control |
| `grant` | sigil | Pass | Clearance |
| `audit` | wyrd | Trail | Flight recorder |
| `agent` | monad | Ranger | Crew |

Some themed words carry their own acronym: wyrd is "Watch Your Robots Decide"; shanti is "SHANTI Handles Agents, Not The Inverse".

An operator can also name their own instance and their agents, and write a personal theme file.
