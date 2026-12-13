# RFC 0001: rita, a control plane for agents

- Status: accepted; historical. Written before the first release, when the project was called rta. The implementation has moved on in places: see [status](../status.md) for what exists, and [RFC 0002](0002-rita-on-top.md) for where it is going.

Dec 12, 2026

## Summary

rita (ṛta, said "rita") is one monorepo that replaces the separate harnesses: a small Rust core that owns the hook loop, policy, grants, audit and metering, with everything else (the dev loop and review pipeline, infrastructure skills, chat channels, the router, the learn loop, organisation profiles) as plugins on one contract.

The core runs unchanged on a laptop, a single machine or a k3s cluster. Its web console shows activity and takes grant approvals, and binds only to loopback and the tailnet. SDKs in Rust, Python and Elixir wrap the same wire protocol, so a plugin can be written in any of them.

This RFC combines the design notes, contracts and documents of three earlier projects (the earlier guard harness, the earlier router and the earlier dev-loop tool) and supersedes them. Status at the time of writing: draft for review.

## What this is: a control plane above the harness

"Harness" no longer describes this project. A harness is the runtime that drives one model through one session: Claude Code, pi and Codex are harnesses. This project sits above them. It decides what any of them may do, records what they did, routes work between them, and runs them unattended.

| Layer | What it is | Examples | In this RFC |
| --- | --- | --- | --- |
| Model | The LLM | Claude, a local model | Chosen by the `router`; reached through the harness |
| Harness | The agent runtime: tool loop, context, hooks | Claude Code, pi, Codex | Plugged in through an `adapter`; replaceable, several at once |
| Control plane | Policy, grants, audit, meter, routing, console | The earlier guard harness's hooks and hub, the earlier router, the earlier dev-loop tool's gates | The `core` and its plugins: this project |
| Fleet | Agents running without a terminal, on machines and clusters | An on-call watch, a nightly loop, a queue worker | `agent` definitions run by the deploy targets |

Consequences for the design:

- **The word.** The project is named `rita`, not "harness"; see *Naming*. Where `harness` still appears in this document it means the earlier guard harness's binary or the layer below.
- **More than one harness.** The `adapter` contract is the only place that knows a harness's hook format. Claude Code is first. pi is second: the earlier guard harness deferred it, and adding it is the test that the contract is not Claude-shaped. A harness with no hooks is covered by the `gate` command, which any wrapper can call before a tool runs.
- **Headless agents.** An agent definition can run with no operator attached: `rita agent start <id> --headless --target <t>`. The control plane starts the chosen harness in non-interactive mode inside a sandboxed runner, feeds it events or a queue, enforces the same policy and budget, and reports through channels. When it meets something only a person can decide, it files a grant request or hands the session to an operator. Prior art: the earlier guard harness's git-backed task queue with escalation to Remote Control (archived), its Remote Control keeper, and the earlier dev-loop tool's loop launcher with lock, timeout and reaping.
- **Functionality beside the harness** stays out of the harness: deploys, on-call watching, review gates, learning and cost control work the same whichever harness did the coding.

## Goals and non-goals

| # | Goal | How this RFC meets it |
| --- | --- | --- |
| 1 | Pluggable, modular system | One plugin contract (JSON over stdio or HTTP); the core ships with zero plugins enabled |
| 2 | Web server for activity and grants, loopback and tailnet only | A `console` service in the core; refuses to bind any other interface |
| 3 | Runs on local, single machine and k3s | One binary, three run modes, one storage trait |
| 4 | Skills for local and remote k3s and for VMs (Fly.io) | An `infra` provider interface with `k3s` and `fly` plugins |
| 5 | Optional Slack, Discord, web UI | A `channel` plugin kind; none is required |
| 6 | Rust core, SDKs in Rust, Elixir, Python | A versioned wire protocol; SDKs are thin wrappers and share conformance tests |
| 7 | One monorepo | Layout under *Monorepo layout* |
| 8 | Forks add profiles and functionality easily | Profiles are a directory plus a manifest; forks never patch core |
| 9 | Sliders and self-analysis for guardrails, tokens, resources | Every plugin declares its cost and its rules; `inspect` reports them per installed piece |
| 10 | High-level e2e tests that protect the core loop | Scenario suite with a scripted fake model; a merge gate |
| 11 | Self-learning from sessions, easy sharing upstream | Eval-gated improve loop; findings exported as a branch and a PR |

**Non-goals**

- A new agent runtime. rita wraps Claude Code and other agent CLIs; it does not replace their loop.
- A public or multi-tenant service. The console never listens on a public interface.
- Hosting models. Local inference stays an optional plugin.
- Rewriting the earlier router in Rust in phase 1. It runs as a Python plugin first.

## What we keep from each project

Three earlier projects did three different jobs: the earlier guard harness enforced, the earlier router decided, and the earlier dev-loop tool did the work. The new core keeps that split and makes each a replaceable part. From enforcement it keeps deny-only layered policy, operator-only time-boxed grants and deny messages that name a fix; from routing, one metered chokepoint for model calls, masking at every boundary, and an eval-gated improve loop; from the dev loop, the exit code as the only truth, receipts bound to exact bytes, shadow-first routers and CI ratchets. What none of them had alone was one plugin contract, one web surface and profiles that compose.

## Prior RFCs and what happens to them

The earlier projects' design notes are each superseded, merged into this RFC or dropped; none stays authoritative. The lesson from reading them side by side: where a document and the code disagreed (for example on the order of a router's layers), the code was the truth, and a record named in prose but never defined in code (`decision/v1`) is defined here, as a schema. Designs kept as live plans rather than accepted records were treated as proposals, and a dark feature is enabled only with a paired control, frozen thresholds and a rollback result.

## Architecture

The core is what must be fast, must work with nothing else installed, or must be trusted (the earlier guard harness's rule). Everything else is a plugin. The earlier guard harness's binary was 29,494 lines of Rust and did nearly everything; the target core is a fraction of that.

(diagram: see [architecture](../architecture.md))

Agents and the operator talk only to the core; the core talks to plugins over one protocol; a profile decides which plugins load.

**In the core (Rust, one static binary)**

| Part | Job | Fails |
| --- | --- | --- |
| Event loop | Receives agent events (session start, prompt, pre-tool, post-tool, session end) from adapters and fans them out to plugins | Open for hints, closed for policy |
| Policy | Evaluates deny-only rules in layers: core, profile, plugin, control plane | Closed |
| Grants | Operator-issued, scoped, time-boxed exceptions; agents can never grant | Closed |
| Audit | Append-only record of every decision, deny, grant and model call, inputs hashed | Closed |
| Meter | Prices every model call and samples each plugin's CPU, memory and wall time | Open |
| Secrets | Resolves credentials from `pass` or the platform store; plugins receive handles, not values | Closed |
| Plugin host | Starts, supervises and times out plugins; checks their declared capabilities | Open per plugin |
| Store | One trait, three backends: SQLite file, Postgres, remote control plane | Closed |
| Console | HTTP UI and API for activity and grants | Refuses to start on a public bind |

**Outside the core (plugins)**

Agent adapters (Claude Code first), routers, guards (masking, git, SQL), infra providers (k3s, Fly), channels (Slack, Discord), the learn loop, ergonomics (workspaces, statusline, shell), and profiles.

**The core loop the tests protect**

1. *Preflight*: prove once that the run is safe (no production credentials loaded, budget left, masker self-test), and collect every question up front.
2. *Route*: a router plugin returns a `decision/v1` record. It is a hint and fails open.
3. *Act*: the agent investigates, codes, reviews. Each tool call passes policy; a rule that names a grant returns an ask instead of a deny.
4. *Record*: audit and meter rows are written before the call returns.
5. *Learn*: at session end, scrubbed outcomes feed the learn plugin.

**`decision/v1`**

```json
{"v": 1, "route": "balanced", "kind": "build", "owner": "sre",
 "reason": "rule: deploy", "confidence": 0.75, "layer": "rule",
 "alternatives": ["deep"], "policy": ["no-prod-writes"], "ms": 4}
```

The fields are the union of what the earlier router's decision function and its `routerd` service returned. Policy may read the record to tighten a rule, never to loosen one.

**Rules every part follows**

These come from all three earlier projects and are checked by tests, not left to convention.

- *Deny-only layering.* A lower layer can narrow, never add or loosen (the earlier guard harness's policy, the earlier dev-loop tool's router layers).
- *One switch per feature.* Each new behaviour has one `off`, `shadow`, `enforce` setting owned by the profile; a missing value means `off` with an alert. Routers and learners ship in shadow first.
- *The exit code is the truth.* The core re-runs the check and reads the result; an agent's report of success is never recorded as success. Ran, clean, skipped and errored are distinct states.
- *Every guard is seen red.* A guard ships with a seeded failure that proves it can fail.
- *Missing data is never headroom.* A stale capacity or budget reading means no, not yes.
- *Every blocking state has an exit* that the block itself cannot suppress, and the deny message names it.
- *Generic core, bound at install.* No hostnames, people or organisation identifiers in `crates/`, `proto/` or shared plugins; a CI check enforces it.

## Plugin model and SDKs

A plugin is a directory with a manifest and one or more programs that speak the wire protocol. The protocol is the product; each SDK is a thin wrapper over it.

**Manifest (`plugin.toml`)**

```toml
[plugin]
name = "k3s"
version = "0.1.0"
kinds = ["infra", "skill"]
protocol = 1

[run]
command = ["bin/k3s-plugin"]
transport = "stdio"        # or "http" on loopback

[capabilities]
events = ["pre_tool", "session_start"]
secrets = ["kubeconfig:lab"]
network = ["tailnet"]
writes = ["cluster:lab"]

[cost]
context_tokens = 1800      # rules and skill text it adds to a session
model_calls = "none"
```

The host refuses anything a plugin does that it did not declare. The `[cost]` block is what the sliders read.

**Plugin kinds**

| Kind | Contract | First implementations |
| --- | --- | --- |
| `adapter` | Translates one agent's hooks into core events and back | Claude Code; `gate` CLI for anything else |
| `guard` | Returns deny, context or nothing for an event; cannot lift a deny | `mask`, `gitguard`, `sql-readonly`, the earlier dev-loop tool's permission floor |
| `router` | Returns `decision/v1` for a prompt; starts in shadow mode | `learned` (from the earlier router); the earlier dev-loop tool's headroom router |
| `loop` | Runs a staged workflow as a state machine, one stage per run, state on a ledger | The earlier dev-loop tool's dev loop |
| `review` | Runs lenses over a diff and returns findings with signed receipts | The earlier dev-loop tool's review pipeline |
| `gate` | Decides whether a change may merge; publishes a status on the head commit | The earlier dev-loop tool's merge gate |
| `delegate` | Hands a bounded task to another model in a sandbox, metered | `codex-delegate` |
| `infra` | Provider interface under *Infrastructure skills* | `k3s`, `fly` |
| `channel` | Delivers notifications and returns operator replies and approvals | `slack`, `discord`, `web` |
| `skill` | Agent-facing instructions plus optional MCP tools | Organisation skills, the earlier dev-loop tool's 29 skills |
| `learn` | Consumes scrubbed session outcomes, proposes changes | The earlier router's improve loop; the earlier dev-loop tool's playbook evolution |
| `app` | A small loopback web or MCP service | `todo`, `recap`, `playbook-mcp` |

**Wire protocol v1**

- JSON, one object per line on stdio, or the same bodies over loopback HTTP.
- Request: `{"v":1, "event":..., "input":..., "session":..., "decision":...}`. Reply: `{"decision":"deny","reason":...}`, `{"context":...}` or `{}`.
- A crash or a timeout counts as no opinion for hints, and as a deny for a plugin a profile marks `required`.
- Plugins call back into the core for config, paths, secrets, metering and the store (`api` verbs). They never read config or secrets themselves.
- MCP is supported as a second transport for `skill` and `app` plugins, since agents already speak it.

**Modular without overhead**

Pluggable must not mean a process start and a JSON round trip on every keystroke. Four design rules keep the cost of a plugin at zero when it is off and small when it is on.

1. *One contract, three ways to load it.* The same interface is met in whichever way suits the path it sits on.

| Tier | How it runs | Cost per event | Used for |
| --- | --- | --- | --- |
| Built-in | A Rust crate compiled into the binary behind a feature flag; a direct function call | Microseconds | Anything on the prompt or tool-call path: policy, permission floor, masking, git guards |
| Warm | A long-lived process the daemon keeps running; one message over a local socket | A few milliseconds | Routers, the Python and Elixir plugins that answer events |
| On demand | Started when needed, stopped when idle | A process start | Everything off the event path: infra, review, learning, channels, apps |

2. *A resident daemon, a thin client.* The agent's hook runs a small client that hands the event to an already-running daemon over a Unix socket. Nothing is loaded, parsed or connected at prompt time. If the daemon is down, the client evaluates core policy itself and starts it.
3. *Pay only for what is subscribed.* A plugin declares the events it wants. An event with no subscribers costs one table lookup. A disabled plugin has no process, adds no context tokens and is not read from disk.
4. *Deadlines, in parallel.* Subscribers to one event are called at once, each against the time budget in its manifest. A hint that misses its deadline is dropped; only a `required` guard can make the operator wait, and the console shows which one did.

The twelve plugin kinds are labels over this one contract, not twelve interfaces. A kind fixes which events a plugin may subscribe to and what it may return; the manifest, protocol, SDK calls and tests are the same for all of them.

To keep the core clean over time, CI holds three ratchets on `crates/core`: its line count and its dependency count may not grow without a maintainer's sign-off, and it may not import any plugin.

**SDKs**

| SDK | Starting point | Primary use |
| --- | --- | --- |
| Rust | Extracted from the core's own built-in plugins | Guards and adapters on the hot path |
| Python | `sdk/python` (`harness_sdk.py` 105 lines, `harness_mcp.py` 189 lines, stdlib only) | The learned router, the learn loop, quick skills |
| Elixir | New | Long-running supervised plugins: channels, infra watchers |

Every SDK ships `on(event)`, `deny`, `context`, `api`, and `simulate` for tests, and passes one shared conformance suite of recorded request and reply pairs. A language with no SDK can still write a plugin by reading stdin.

## Console: activity and grants

The console is one web server in the core. It replaces the hub UI (seven pages on loopback port 8765), the earlier router's UI (ten pages on a loopback port, no auth) and `recap serve` (port 18790).

**Bind rules, enforced in code**

- Default bind is the loopback address. The only other accepted address is the machine's tailnet address.
- The wildcard (all-interfaces) address, a LAN address or a public address is a startup error, not a warning. There is no override flag.
- On the tailnet, each request's caller is resolved with `tailscale whois` and checked against an allowlist of users.
- Every request passes a Host and Origin check, as the earlier guard harness and the earlier router already do.
- In k3s the pod listens on loopback and a Tailscale sidecar or the Tailscale operator exposes it. No Ingress and no LoadBalancer. This closes the gap where the earlier router binds the wildcard address behind a Service with no auth.

**Pages**

| Page | Shows | Comes from |
| --- | --- | --- |
| Activity | Live sessions, tool calls, denies, decisions, by device and repo | Hub Today and Sessions; the earlier router's Runs |
| Grants | Pending asks with rule, reason, scope and requested duration; approve, deny, revoke | New; replaces `! harness grant` as the only path |
| Rules | What is enforced where, by hash; drift between devices; overrides and conflicts | The earlier guard harness's rules reporting |
| Usage | Tokens and dollars by plugin, model, purpose and day; CPU and memory by plugin | The earlier router's ledger |
| Dials | The sliders under *Introspection* | New |
| Evals | Scenario scores, variant comparison, improve history | The earlier router's Evals and Timeline |
| Plugins | Installed, enabled, declared capabilities, health | Hub Fleet |

**Grant flow**

1. A tool call matches a rule that names a grant, for example `no-op-cli` names `op-cli`.
2. With no active grant, the adapter returns an ask and the core opens a pending grant.
3. The operator approves in the console, the CLI or a channel, choosing a scope (this session, or a duration up to the 8-hour cap).
4. The call proceeds and is audited as `granted`.

Agents are denied the grant command, the grant store and the console's write API. A channel approval counts only when the channel plugin proves the sender is an allowed operator.

## Deployment targets

The same binary and the same plugin set run in three modes. Only the store, the supervisor and the way the console is exposed change.

|  | Local | Single machine | k3s |
| --- | --- | --- | --- |
| Typical host | Laptop, inside the agent's session | One always-on box or VM | Local or remote k3s cluster |
| Core runs as | CLI plus an on-demand daemon | systemd or a Podman Quadlet unit | Deployment, 1 replica |
| Plugins run as | Child processes | Child processes or containers | Sidecars, or Jobs and CronJobs for batch work |
| Store | SQLite file | SQLite or Postgres | Postgres, or SQLite on a PVC for one replica |
| Console reach | Loopback | Loopback plus `tailscale serve` | Loopback in the pod plus the Tailscale operator |
| Secrets | `pass` or the OS keychain | `pass` or systemd credentials | Kubernetes Secrets, mounted read-only |
| Isolation | The agent's own sandbox | Rootless, read-only root, capabilities dropped | Restricted Pod Security, default-deny NetworkPolicy, quota |
| Starts from | `rita up` | `deploy/single/install.sh` | `kustomize build deploy/k3s` |

Rules that hold in every mode:

- A device with no control plane still enforces core and profile policy (hub mode `off` today).
- Agents on many devices can report to one single-machine or k3s instance; that instance is the fleet view.
- Cluster and cloud targets need an explicit confirmation, as the earlier router's `CONFIRM=1` does today.
- No image registry is required for k3s. `load-image.sh` imports images on each node; a registry is optional.

## Infrastructure skills: k3s and VMs

Infrastructure management is a plugin kind, `infra`, with one provider interface. Each provider ships a skill (the instructions an agent reads) and tools (what it can call). None of the earlier projects had this: the earlier guard harness has no cluster or VM management, and the earlier router only deploys itself.

**Provider interface**

| Verb | Meaning | Default policy |
| --- | --- | --- |
| `list`, `status`, `logs` | Read state | Allowed |
| `plan` | Show what a change would do | Allowed |
| `apply` | Create or change resources | Ask (grant `infra:<target>`) |
| `exec` | Run a command in a workload | Ask |
| `scale`, `restart` | Bounded operational changes | Ask; allowed for targets tagged `dev` |
| `destroy` | Delete resources | Deny unless a grant names the exact resource |
| `cost` | Report current spend and resource use | Allowed |

A target is a named entry in the profile (`lab`, `fly-personal`) with a kind, a credential handle and tags. Policy is written against verbs and tags, so one rule set covers every provider.

**First providers**

| Provider | Manages | Notes |
| --- | --- | --- |
| `k3s` | Local k3s (install, upgrade, reset) and remote clusters over the tailnet (kubeconfig handle) | Wraps `kubectl`, `kustomize` and `k3s ctr`; reuses the earlier router's namespace, quota, priority and NetworkPolicy manifests as the default tenant template |
| `fly` | Fly.io apps and Machines: create, start, stop, destroy, volumes, secrets | Reuses the `fly machine run --rm` batch pattern; includes a reaper for idle Machines |
| `ssh-vm` | Any VM reachable over SSH on the tailnet | The fallback for a plain single machine |

Adding a provider means implementing the verbs and shipping a skill file. `tools/new-plugin.sh infra <name>` scaffolds both, as `tools/new-extension.sh` does for extensions today.

Two interfaces sit beside the providers, both taken from the earlier dev-loop tool:

- **Runner**: where a check such as `make ci` executes. Implementations are a git worktree, a disposable container (no network, no credentials, capabilities dropped) and a scratch pod through the `k3s` provider. A missing image or runner is a failure, never a pass.
- **Forge**: pull requests, commit statuses and CI verdicts. Implementations are Gitea (the earlier dev-loop tool's forge) and GitHub. GitOps delivery through Argo CD and secrets through Vault ExternalSecrets are skills on top, as they are today.

rita can deploy itself through these providers: `rita deploy k3s --target lab` is the `k3s` provider applying `deploy/k3s`.

## Channels: Slack, Discord, web UI

A channel is an optional plugin that carries messages between rita and the operator. With no channel installed, the console and the CLI are enough.

**Channel interface**

| Call | Direction | Used for |
| --- | --- | --- |
| `notify(event)` | Out | Alerts, session summaries, eval results, budget warnings |
| `ask(question, options)` | Out, awaits a reply | Preflight questions, grant requests |
| `on_message(sender, text)` | In | Starting a task, answering an ask |
| `identify(sender)` | In | Maps a channel user to an operator; unknown senders are ignored |

**First channels**

| Channel | Transport | Starting point |
| --- | --- | --- |
| `web` | The console's own inbox | Hub alerts with Web Push |
| `slack` | Socket Mode, so no public webhook is needed | The `slack` skill and an existing team bot |
| `discord` | Gateway websocket, also outbound-only | New |

Rules for every channel:

- Outbound connections only. A channel never opens a listening port, which keeps the loopback and tailnet rule intact.
- Everything sent passes the masker first when the profile enables it.
- A grant approved in a channel is recorded with the channel, the sender and the message id.
- Channels receive summaries and asks, not transcripts. Full detail stays in the console.

## Agents: on-call, advisor, reviewer, and new specialists

An agent is a named role: one file that binds a purpose to triggers, skills, a model alias, a policy scope and a budget. A new specialist is a new file, created with one command; it needs no new code unless it needs a new tool.

**Agent definition (`agents/on-call.toml`)**

```toml
[agent]
id = "on-call"
extends = "sre"                    # inherit skills, rules and scenarios
purpose = "Watch production signals, triage, page a human with evidence"
model = "alias:triage"             # the profile binds the alias to a model

[triggers]
loop = "loops/on-call-sentinel.json"   # loop-spec/v1: cadence, verified stop
events = ["alert.fired", "deploy.finished"]

[skills]
use = ["honeycomb", "logs", "k3s:read", "runbook", "timeline-correlate", "blast-radius"]

[policy]
scope = "read-only"
grants = ["infra:restart"]         # may ask for these; never holds them

[budget]
usd_per_day = 5

[report]
channel = "slack:#on-call"
ledger = "findings/on-call/"
```

From this one file rita generates the Claude Code subagent, the router's specialist entry and a scenario stub. The earlier router already planned this (`agents/<id>.yaml` producing a router profile and a subagent, from a catalog of specialists); the earlier dev-loop tool has 38 hand-written agent files that become definitions.

**The first three roles**

| Role | Triggered by | Reads | Produces | May not |
| --- | --- | --- | --- | --- |
| On-call | A scheduled sentinel loop; alert and deploy events | Metrics, errors, logs, cluster state, recent deploys and merges | A triage note with evidence and blast radius; a page through a channel; a proposed fix as a draft PR or a grant request | Change production without a grant; close its own incident |
| Improvement advisor | A daily or weekly loop; new feedback arriving | User feedback, session-replay and funnel summaries, support threads, survey answers | A ranked list of proposed improvements, each with the evidence behind it, filed as findings or tickets | Change the product; see unmasked user data |
| Self-reviewer | A PR leaving draft; the loop's REVIEW stage | The diff, the spec, test results | Findings with quoted evidence and a signed receipt; a commit status | Approve a change written in its own context; merge |

**How each one stays honest**

- *On-call* runs as a `loop-spec/v1` sentinel, so its only stops are a verified condition or the operator. It starts from the earlier router's SRE variant tools (`timeline_correlate`, `runbook`, `blast_radius`) and an organisation's on-call ledger. Remediation goes through the grant flow; a restart on a `dev` target can be pre-granted, anything on production asks.
- *Improvement advisor* only advises. Everything it reads passes the masker first, and its proposals enter the same findings and pull-request path as learned changes, so a person decides what ships.
- *Self-reviewer* runs in a fresh context with read-only tools and no access to the author's reasoning, as the earlier dev-loop tool's isolated lenses do. A different model family is preferred and the receipt records whether it was. The earlier guard harness's review gate keeps a PR in draft until the receipt exists.

**Spinning up another specialist**

```sh
rita agent new billing-sre --from on-call     # copy a role and edit it
rita agent test billing-sre                   # run its scenarios against the fake model
rita agent start billing-sre --target single  # local, single machine or k3s
```

- `new` writes the definition, a scenario stub and, if asked, a skill skeleton. `--from` any existing agent, or a bare template.
- A specialist inherits its parent's policy scope and can only narrow it, the same rule as profiles.
- Signal sources (an observability backend, an error tracker, a session-replay tool, a database read replica) are `skill` plugins with read-only tools and a credential handle. Adding a source makes it available to every agent whose policy allows it.
- Running agents appear on the console's Activity page with their spend, their last finding and their open grant requests. `rita agent stop` or the console ends one.
- An agent that is always on runs as a supervised process on a single machine or as a Deployment or CronJob in k3s; one that answers events runs on demand.

## Monorepo layout

One repository, one Cargo workspace for Rust, and one directory per plugin whatever its language.

```
.
├── crates/
│   ├── core/            # event loop, policy, grants, audit, receipts, meter, secrets, plugin host
│   ├── store/           # store trait; sqlite, postgres, remote backends
│   ├── console/         # web server and UI assets
│   ├── cli/             # the `rita` binary
│   └── sdk/             # Rust SDK
├── sdk/
│   ├── python/
│   ├── elixir/
│   └── conformance/     # recorded request and reply pairs every SDK must pass
├── proto/               # wire protocol v1, decision/v1, loop-spec/v1, review-finding/v1 as JSON Schema
├── plugins/
│   ├── adapters/claude-code/
│   ├── guards/{mask,gitguard,sql-readonly,permission-floor}/
│   ├── routers/{learned,headroom}/   # the learned router and the headroom router, imported with history
│   ├── loop/dev-loop/   # the staged dev loop
│   ├── review/          # lenses, synthesizer, verifier, receipts
│   ├── gate/            # merge gate; forge adapters for Gitea and GitHub
│   ├── delegates/codex/
│   ├── infra/{k3s,fly,ssh-vm}/
│   ├── channels/{web,slack,discord}/
│   ├── learn/           # improve loop, playbook evolution
│   ├── memory/          # optional: continuity, compaction
│   └── ergonomics/{ws,statusline,shell,rc-keeper}/
├── agents/              # role definitions: on-call, advisor, self-reviewer, specialists
├── skills/              # agent-facing skills shared by agents and profiles
├── profiles/
│   ├── minimal/
│   ├── personal/
│   └── example/         # a worked example with synthetic data
├── orgs/                # organisation modules, each its own repository mounted here
│   └── example/         # a worked example; real modules stay in their own repositories
├── scenarios/           # e2e and eval scenarios, with fixtures
├── deploy/{local,single,k3s}/
├── tests/e2e/           # simulated stack: fake model, fake services
├── findings/            # shared lessons and proposed changes (see *Learning and sharing*)
├── docs/rfcs/
└── tools/               # new-plugin.sh, new-profile.sh, release
```

Build and test are per directory, so a Python-only change does not rebuild Rust. CI runs the conformance suite and the core-loop scenarios on every pull request, plus the earlier dev-loop tool's ratchets: per-file type-check errors may only shrink, the test count may not drop, and always-loaded rule text stays under a byte budget. A `CODEOWNERS` file marks `crates/core` and `proto` as needing the maintainers' review; plugins and profiles do not.

## Developing on it: simple and fast

A contributor goes from a fresh clone to a passing test in one command, and from an edit to seeing its effect in seconds. Development speed has budgets and CI checks, the same as runtime speed.

**The whole workflow is five commands**

```sh
make setup                  # toolchains and dependencies; no credentials, no cluster
rita dev                    # run a session on this checkout; plugins reload on save
rita plugin new guard foo   # scaffold a plugin, its manifest and a first scenario
rita test foo               # that plugin's scenarios against the fake model
make check                  # exactly what CI runs for the files you changed
```

**What makes it fast**

| Rule | Effect | Fixes |
| --- | --- | --- |
| Rules, policy, skills and profiles are data loaded at run time | Editing one needs no rebuild; the daemon reloads it on save | The earlier guard harness compiles rules and config into the binary, so a rule change means a new build |
| A plugin is built and tested on its own | A Python or Elixir plugin never triggers a Rust build; a Rust plugin builds only its crate | One 29,494-line crate today |
| `rita dev` runs plugins from the working tree | Edit, save, re-prompt; no install step | `sync --local` pins a checkout but still installs |
| Every SDK has `simulate` | A plugin's handler is tested as a function call, with no agent and no daemon | Already true for the Python SDK |
| The fake model is the default | Tests cost nothing, need no key and are repeatable | The earlier router's evals spend real money per sweep |
| `make check` equals CI | No surprise failures after pushing | The earlier dev-loop tool's pre-commit script is already shared with CI |
| Change-scoped CI | A pull request runs only the checks for the paths it touches, plus the core-loop gate | The earlier dev-loop tool's full review gate has taken about two hours on one run |

**Proposed budgets, checked in CI**

| Step | Target |
| --- | --- |
| Fresh clone to first passing test | 5 minutes |
| Incremental build of the core after a one-line change | 10 seconds |
| Save a rule, skill or profile to seeing it in a session | 1 second |
| One plugin's scenarios | 30 seconds |
| Core-loop gate, simulated | 3 minutes |
| Full CI on a typical pull request | 10 minutes |

**What keeps it simple**

- One way to configure: a profile file. A plugin reads settings through the core, not from its own environment variables. The earlier dev-loop tool's behaviour is spread across dozens of environment variables today.
- One way to extend: the scaffold. It produces a plugin that already passes its own test, so the first change a contributor makes is to working code.
- One language is enough. Nobody needs Rust to write a plugin, or Python to change the core.
- Errors say what to do next. A manifest that fails validation, a missed deadline or a denied capability names the field and the fix, as deny messages already must.
- Each plugin directory has a short README with its purpose, events and one example; the scaffold writes the first draft and a CI check keeps it present.

## Forks and profiles

A fork adds a directory under `profiles/` and, if it needs new behaviour, directories under `plugins/`. It never edits `crates/` or `proto/`, so pulling upstream does not conflict.

A profile merges what are three separate things today: the earlier guard harness's device profiles (`machines/<device>/profile.env`, `config/*.json`), an organisation plugin's module profiles (`minimal`, `safe`, `full`), and the earlier router's variants (an overlay plus hooks).

**Profile manifest (`profiles/example/profile.toml`)**

```toml
[profile]
name = "example"
extends = "minimal"

[plugins]
enable = ["mask", "learned", "slack", "k3s"]
required = ["mask"]              # a crash here denies instead of passing

[policy]
files = ["policy/no-prod-writes.json", "policy/pii.json"]

[dials]
guardrails = "strict"
budget_usd_per_day = 20

[targets.example-dev]
kind = "k3s"
credential = "kubeconfig:example-dev"
tags = ["dev"]

[overrides.device.workstation]
plugins.enable = ["rc-keeper"]
```

**Layering rules**

- Order: core, then each profile in its `extends` chain, then device overrides, then the operator's local file.
- Policy only tightens down the chain. A profile cannot remove a core rule, and a device cannot remove a profile rule.
- Dials can move either way, but only within the range the parent layer allows.
- Every override is declared, so the console's Rules page can show what differs from upstream and why (the earlier guard harness's `overrides:` field).

**Keeping a fork current**

- `rita fork sync` rebases the fork onto upstream and runs the core-loop scenarios with the fork's profile before it reports success.
- A check refuses personal hostnames, endpoints and names in anything proposed upstream, as `check-personal-refs.py` does today.
- An existing organisation plugin enters as an organisation module plus skill plugins. Its per-module tagging maps directly onto plugin manifests.

## Organisation modules

Everything specific to one organisation lives in one organisation module, `orgs/<org>/`, and nowhere else. The core, the SDKs and the shared plugins contain no organisation's names, hosts, repositories, people or data shapes.

Recommended: each organisation module is its own private repository, mounted into the monorepo at `orgs/<org>` by path. The monorepo can then be shared with people outside the organisation, and the organisation's content keeps its own access rules. Only `orgs/example/` lives in the shared tree.

**What an organisation module holds**

```
orgs/example/
├── org.toml          # name, extends, which plugins and agents it enables
├── profiles/         # the organisation's profiles, a strict variant, per-device overrides
├── policy/           # no-prod-writes, PII rules, production markers
├── mask/             # people dictionary, extra secret patterns
├── sources/          # repositories and schemas to index; glossary seeds
├── skills/           # organisation skills and runbooks
├── agents/           # organisation specialists
├── targets/          # clusters, Fly apps, credential handles (names, never values)
├── scenarios/        # masked scenarios drawn from real prompts
└── findings/         # lessons that stay inside the organisation
```

**What moves**

Organisation skills, hook rules and profiles move to the module's `skills/`, `policy/` and `profiles/`. Production markers and the credential names checked at preflight move to the module's `policy/`, and the core check reads the list from the module. Source repositories, glossary terms and people dictionaries move to `sources/` and `mask/`. App names, clusters and credential handles move to `targets/`; generic tools such as a reaper for leaked Fly Machines stay in the shared provider.

**How the boundary is kept**

- A CI check fails any pull request that adds an organisation identifier outside `orgs/`. The earlier dev-loop tool's external-identifier check and the earlier guard harness's `check-personal-refs.py` are merged into one check, with the identifier list supplied by each organisation module.
- The core-loop scenarios use synthetic fixtures only. Organisation scenarios run in that organisation's CI.
- `rita share` refuses to export anything under `orgs/` to the shared `findings/`; a lesson is generalised first or stays inside.
- An organisation module can add and tighten. It cannot patch core or loosen a core rule, the same as a profile.

## Introspection: dials and self-analysis

Every installed piece reports three things on one screen and from one command, `rita inspect`: what it blocks, what it costs in tokens, and what it costs in machine resources.

**What is measured**

| Measure | Source | Granularity |
| --- | --- | --- |
| Guardrails in effect | Policy layers and each guard plugin's declared rules, by hash | Rule, plugin, profile, device |
| Guardrail activity | Audit: denies, asks, grants, recoveries after a deny | Rule, session, day |
| Context tokens added | Measured size of rules, skills and tool definitions each plugin puts in a session | Plugin |
| Model spend | Meter: every model call priced before it returns, tagged with purpose and run | Plugin, model, purpose, day |
| Machine resources | CPU time, peak memory, wall time, disk per plugin process | Plugin, session |
| Friction | Questions asked, permission prompts, corrections, interruptions | Session, scenario |

Declared cost in `plugin.toml` is compared with measured cost, and a plugin that exceeds its declaration is flagged. Prices come from one table in the core, not from each plugin's config.

**Dials**

| Dial | Low end | High end | What it changes |
| --- | --- | --- | --- |
| Guardrails | `open`: core rules only | `strict`: all profile guards required, asks become denies | Which guard plugins load and how they fail |
| Autonomy | Ask before each risky step | Preflight once, then run | How asks are batched |
| Budget | Tight caps per run and per day | Loose caps, still under a hard total | Hard caps; a call over the cap is refused |
| Context | Rules and skills loaded on demand | Everything loaded at start | Tokens added per session |
| Routing | Always the default model | Cheapest route the router trusts | Whether router hints are applied |
| Learning | Off | Propose and apply after evals pass | What the learn plugin may change |

A dial is a named preset over ordinary config keys, so its effect can be read and diffed. Two limits carry over from the earlier router: guardrail and masking keys cannot be changed from the console's config API, and nothing automated may raise a budget. The earlier router's UI can raise `budget.total_usd` today; that path is removed.

**Self-analysis**

`rita inspect --explain` answers three questions from the data above: which rules never fire (candidates to remove), which rules fire and are always granted (candidates to relax or script), and which plugins cost tokens without being used.

## End-to-end tests for the core loop

A pull request merges only if the core-loop scenarios pass with no plugins, with the `minimal` profile, and with each profile in the repository. The suite needs no credentials and no network.

**How it runs**

- The stack is simulated: a fake model scripted by scenario tags (`[scenario:<name>]`, as `tests/e2e` does today), fake external services, a real core, real plugins.
- One scenario format serves tests and learning. It is the earlier router's YAML: `task`, `fixtures`, `answers`, `expect`, `grader`, `comfort`.
- Scenarios run against all three deployment modes: local in process, single machine in a container, k3s in a throwaway `k3d` or `k3s` node.

**Core-loop scenarios (the merge gate)**

| Scenario | Proves |
| --- | --- |
| Investigate | A read-only question is answered with no writes and no asks |
| Code | A change is made in a workspace, tests run, a draft PR is prepared |
| Review | The self-review gate runs before the PR leaves draft |
| Deny and recover | A denied call returns a message naming a working fix, and the agent recovers in three tool calls |
| Grant | A rule with a grant produces an ask; approval lets the call through and is audited; the agent cannot self-grant |
| Budget | A run that reaches its cap stops with outcome `over_budget` |
| Plugin failure | A crashing or slow optional plugin changes nothing; a crashing required plugin denies |
| Control plane down | Core and profile rules still deny; the session still works |
| Mask | A fixture containing secrets and PII leaks nothing to the model, the audit log or a channel |
| Bind | The console refuses a public bind and rejects a foreign Origin |

Two rules from the earlier dev-loop tool apply to the suite itself. Each scenario has a seeded failure that must turn it red, so a guard that cannot fail is caught. And the Code and Review scenarios assert on exit codes and written receipts, never on the agent's account of what it did.

None of the three earlier projects has a live end-to-end test of its full loop today: the earlier guard harness simulates the hook path, the earlier router runs seven scenarios, and the earlier dev-loop tool tests its loop pieces against fake backends.

**Other layers**

- Conformance: every SDK replays the same recorded protocol exchanges.
- Plugin contract tests: each plugin ships at least one scenario; `tools/new-plugin.sh` generates it.
- Live smoke, run nightly and not as a gate: a small set of scenarios against a real model with a $1 cap, as the earlier router's nightly eval CronJob does.

The earlier router's own timeline notes that a seven-scenario suite can be gamed. The gate set is therefore deterministic checks only; judged scores are reported but do not gate.

## Performance tests: no lag between the prompt and the loop

Each core part has a latency budget and a benchmark that fails the build when the budget is broken. The number that matters to the operator is the time rita adds between pressing enter and the agent starting work.

The targets below are proposals, to be replaced by measured baselines in phase 1. Two existing limits anchor them: the earlier router's prompt hook already times out at 250 ms and fails silent, and the statusline never waits on the network.

**Budget per core part** (warm process, p99 unless stated)

| Core part | Operation measured | Proposed target | Why it could lag |
| --- | --- | --- | --- |
| CLI start | Process start to first event read, cold | 30 ms | A hook is a fresh process on every event |
| Event loop | Dispatch of one event with zero plugins | 2 ms | Serialisation, queueing |
| Policy | One tool call against 200 rules in 4 layers | 1 ms | Regex count grows with profiles |
| Grants | Lookup of an active grant | 0.5 ms | File lock contention |
| Audit | Append one record with hashed input | 2 ms | Disk sync |
| Meter | Price and record one model call | 0.5 ms | Runs on every call |
| Secrets | Resolve a handle, cached | 1 ms; first read measured separately | `pass` and keychains are slow |
| Plugin host | Round trip to a warm stdio plugin | 5 ms | Process wake-up, pipe buffering |
| Store | Write and read back one row, per backend | 3 ms SQLite; 10 ms Postgres | Network hop in k3s |
| Console | Activity page API with 100,000 audit rows | 200 ms | Must never block the event path |

**End-to-end budgets**

| Path | Proposed target | Measured with |
| --- | --- | --- |
| Prompt submitted to agent released, core only | 50 ms at p95 | The e2e stack and the fake model, which records arrival times |
| The same with a router hint | 300 ms hard cap; the hint is dropped at 250 ms | A router plugin with injected delay |
| Tool call requested to allow or deny | 20 ms at p95 with the `minimal` profile | Replay of recorded sessions |
| Grant approved in the console to blocked call resuming | 1 s | Scripted approval |
| Loop stage finished to next stage started | 2 s, excluding the stage's own work | The `loop` plugin with no-op stages |

**How they run**

- Micro-benchmarks live beside each crate (`crates/*/benches`) and run on every pull request that touches that crate. A regression of more than 10% against the stored baseline fails the check.
- The end-to-end timings run nightly in all three deployment modes, and before a release.
- Three stress cases are part of the suite: a slow plugin (it must time out without delaying the others), a full audit disk, and 50 concurrent sessions on one single-machine instance.
- Every plugin's manifest states its own time budget per event. The host measures it in production and the console's Usage page shows time added per plugin beside tokens and memory, so lag is visible on a running system, not only in tests.
- Anything slow is kept off the prompt path by design: console queries, learning, channel delivery and remote store sync are asynchronous, and a test asserts that the event path makes no network call when the control plane is unreachable.

## Learning and sharing

rita learns from sessions by proposing small, testable changes, and applies one only when the scenarios show it does no harm. Sharing a finding is one command that opens a pull request.

**What is captured, on the device, scrubbed**

- Per session: route taken, outcome, cost, questions asked, denies and grants, corrections and interruptions, errors. Counts, ids and fingerprints only; prompt text is masked before it is stored.
- Explicit feedback from the console or a channel (a rating and a note on a run).
- Lessons the agent proposes during a run (the earlier router's `remember` tool), stored as `proposed`.

**What can change**

| Kind of change | Example | Applied by |
| --- | --- | --- |
| Routing rule or route statistics | Send schema questions to the no-model lookup | Learn plugin, after evals |
| Router model | Retrain the learned router's decider on new labelled prompts | Learn plugin, after evals |
| Skill or rule text | A recurring correction becomes a rule | Proposed as a PR; a person merges |
| New scenario | A failure becomes a masked scenario with a synthetic fixture | Proposed as a PR |
| Script | A rule that keeps firing becomes a command | Proposed as a PR |
| Policy, guardrails, masking, budget caps |  | Never changed by learning |

**The gate**

1. Take one candidate. Snapshot the config.
2. Apply it and run the scenarios.
3. Keep it only if no gate scenario fails and the score does not drop; otherwise restore and mark it rejected.
4. Write the decision to the timeline.

Two loosenesses in the earlier router's loop are closed: the 0.01 score tolerance, and operator survey patches being kept whatever the score. An operator can still force a change, and it is recorded as forced.

Three practices come from the earlier dev-loop tool, whose five improvement mechanisms are all propose-only:

- A candidate may touch only an allowlisted set of fields; anything else is rejected before it is tested.
- A candidate is replayed over every recorded run, not a sample; one new failure rejects it.
- The scheduled job commits only the proposal and its report to a branch and opens a pull request that it cannot merge.

Its playbook registry adds two invariants for evolving prompts: a member is removed only by replacement, and credit is given only when ground truth arrives.

**Sharing upstream**

- `rita share` collects accepted changes, new scenarios and lessons into `findings/<date>-<slug>/` with the before and after scores, on a branch named `findings/<profile>/<slug>`.
- It runs the leak audit and the personal-reference check, then opens a draft pull request against the fork's upstream. This reuses the earlier guard harness's `edits save` path.
- `findings/` on the default branch is the shared record. Each entry states where it was observed, the evidence and the change, so another fork can adopt it or decline it.
- Raw session data never leaves the device. Fleet aggregates stay in the fork's own store (the earlier router keeps its training log in a separate private repository today).

## Migration plan

The move happens in phases, each ending at a gate the e2e suite can check, and the old binary keeps working until the core that replaces it passes the same scenarios. The protocol and core come first; console and grants, routers and metering, and the loop, review and gate can then proceed in parallel, with deploy targets, channels and learning after. Cleanup rides along rather than waiting: one hook implementation instead of two, rules and config loaded from the profile instead of compiled into the binary so devices cannot go stale, and every module switch turned into a real plugin enable flag.

## Naming: rita, and name themes

The project is **rita** (ṛta, said "rita"). In the Vedas it is the order that keeps everything running as it should, which the gods uphold but do not own. The repository, the binary and the command are all `rita`. The name was first spelled rta, and the two readings below were written for those three letters.

| Reading | Style | What it says |
| --- | --- | --- |
| **R**oute, **T**rust, **A**udit | Plain | The three jobs: the router, policy and grants, the record |
| **R**TA **T**ethers **A**gents | Recursive | It holds agents on a line; it is not one |

"Harness" is not used for the project: the word names the layer below it, and an earlier design note records the collision with Harness.io. Package, domain and GitHub availability of the name had not been checked.

**Plain names underneath.** Every engineered component has one short, generic name, and that name is the only one in code, config, logs, the API and the audit record.

| Canonical name | What it is |
| --- | --- |
| `core` | The Rust binary: events, policy, grants, audit, meter |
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

**Themed names on top.** A *name theme* is a display layer an operator picks and can switch at any time. Each themed word carries its origin, its meaning and, where it has one, an acronym reading, so the theme explains itself.

```toml
# themes/metaphysics.toml
[theme]
name = "metaphysics"

[terms.audit]
word = "wyrd"
origin = "Old English"
meaning = "The web of what has been done"
acronym = "Watch Your Robots Decide"

[terms.instance]
word = "shanti"
origin = "Sanskrit"
meaning = "Peace"
acronym = "SHANTI Handles Agents, Not The Inverse"

[terms.agent]
word = "monad"
origin = "Leibniz"
meaning = "A self-contained unit kept in step with the others by harmony"
```

- A theme renames what a person reads and types: console labels, CLI subcommands and their help, status lines, channel messages. `rita theme use space` switches it; `--plain` or `theme use plain` turns it off.
- `rita theme explain wyrd` prints a word's canonical name, origin, meaning and acronym. The console shows the same on hover.
- A theme never reaches what a machine reads. Config keys, manifests, protocol fields, log lines, audit records, exit codes and file paths are always canonical.
- Canonical subcommands always work beside the themed ones (`rita wyrd` and `rita audit` are the same command).
- The first time a themed word appears in a message, help text or deny reason, the canonical name follows in brackets, for example "wyrd (audit)". Shared documents, RFCs and findings use canonical names only.
- A theme is per operator, set in their own local file, so two people on one deployment can use different ones.
- A term a theme leaves out falls back to the canonical name. A theme may not map two canonical names to one word, and CI checks that.

**The metaphysics theme.** This is where the other favoured names live.

| Canonical | Word | Origin | Meaning |
| --- | --- | --- | --- |
| `instance` | shanti | Sanskrit | Peace |
| `audit` | wyrd | Old English | The web of what has been done |
| `agent` | monad | Leibniz | A self-contained unit kept in step with the others by harmony |
| `policy` | geas | Celtic | A binding obligation laid on someone |
| `grant` | sigil | Occult | A mark that carries permission |
| `router` | upaya | Buddhist | Skilful means: the right method for the situation |
| `console` | akasha | Indian | The ether in which everything that has happened can be read |
| `watch` | sakshi | Vedantic | The witness that observes without acting |
| `loop` | samsara | Indian | The cycle, turned until the work is done |
| `profile` | dharma | Indian | One's proper role and way of acting |
| `plugin` | tattva | Indian | A principle of reality; one of many |
| `target` | loka | Indian | A world or realm |
| `findings` | sutra | Indian | The thread that holds teachings together |
| `org` | sangha | Buddhist | The community that practises together |

Acronym readings carried by the theme:

| Word | Reading | Style |
| --- | --- | --- |
| wyrd | **W**atch **Y**our **R**obots **D**ecide | Plain |
| shanti | **S**HANTI **H**andles **A**gents, **N**ot **T**he **I**nverse | Recursive |

With this theme an operator's copy answers to `shanti`, its record is the `wyrd`, and the project underneath is still `rita`.

Words considered and left free for personal themes: norn, frith, asha, henad, orlog, maat, wuwei, ananke, egregore, arche, ousia, shunya, purusha, taiji, musubi, aleph, satya, ahimsa.

**Personalising it.** Four layers belong to each operator and are set in their own local file, never in a shared profile.

| Layer | What the operator chooses | Example |
| --- | --- | --- |
| Instance name | A name for their own running copy | `shanti` |
| Name theme | The vocabulary for the parts | metaphysics, outdoors |
| Agent names | A name and short voice for each agent they run | The on-call watch is `heimdall` |
| Personal theme | Their own theme file: any words they like for any term | Built from their own interests |

**Other starter themes.** These are suggestions to edit. Genre words are used in place of any franchise's characters or titles. The outdoors theme keeps the spirit of the names the source projects used.

| Canonical | Outdoors | Space | Video games | Comics |
| --- | --- | --- | --- | --- |
| instance | Camp | Orbiter | Player one | HQ |
| policy | Patrol | Flight director | Referee | Guardian |
| router | Scout | Navigator | Matchmaker | Dispatcher |
| console | Lodge | Mission control | Hub | Headquarters |
| grant | Pass | Clearance | Key | Badge |
| profile | Kit | Flight plan | Loadout | Suit |
| plugin | Pack | Module | Mod | Gadget |
| agent | Ranger | Crew | Party member | Sidekick |
| watch | Lookout | Capcom | Sentry | Night watch |
| loop | Trek | Mission | Quest | Story arc |
| target | Post | Station | World | City |
| audit | Trail | Flight recorder | Replay | Back issues |
| findings | Field notes | Mission report | Codex | Casebook |

| Canonical | Mathematics | Science | Medicine | Philosophy | History |
| --- | --- | --- | --- | --- | --- |
| instance | QED | Lab | Practice | Stoa | Annal |
| policy | Axiom | Control | Protocol | Ethic | Magistrate |
| router | Functor | Classifier | Triage | Dialectic | Quartermaster |
| console | Blackboard | Bench | Nurses' station | Agora | Forum |
| grant | Given | Permit | Consent | Licence | Charter |
| profile | Basis | Method | Regimen | School | Era |
| plugin | Function | Instrument | Instrument | Concept | Guild |
| agent | Solver | Researcher | Clinician | Sage | Envoy |
| watch | Monitor | Observer | Resident | Watchman | Sentinel |
| loop | Proof | Experiment | Rounds | Dialogue | Campaign |
| target | Domain | Field site | Ward | Polis | Province |
| audit | Derivation | Lab notebook | Chart | Journal | Annals |
| findings | Theorems | Papers | Case notes | Treatises | Chronicle |

The rest of this document uses the canonical names and the command `rita`.

## Open questions

- [ ] Does the earlier dev-loop tool join the monorepo, or does the monorepo consume it as a plugin that stays in its own repository?
- [ ] Which account owns the monorepo, with organisation modules kept as forks or mounted repositories?
- [ ] Which forge and tracker are first-class: GitHub, Gitea, or both; and is a tracker a required ledger for the loop or one of several?
- [ ] Two routers exist (the learned router, the headroom router). Do they compose as stages (the learned router picks the kind, headroom picks the pool), or does one win?
- [ ] k3s delivery: plain kustomize, as the earlier router does, or Argo CD GitOps with SealedSecrets or Vault, as the lab cluster and the earlier dev-loop tool already assume?
- [ ] Does the Fly provider absorb an existing reaper for leaked Machines, or does the reaper stay separate?
- [ ] Does the learned router stay in Python for good, or is the hot path (`routerd`, the decider) ported to Rust later? The same question applies to the earlier dev-loop tool's 3,214-line bash merge gate.
- [ ] Elixir SDK priority: last phase as written, or earlier if an organisation module needs it?
- [ ] An earlier design left Python versus TypeScript on Bun open for apps. This RFC assumes Python; the earlier dev-loop tool's mods use TypeScript hook modules. Confirm.
- [ ] Which agents besides Claude Code need an adapter in the first year (Codex is already a delegate and reviewer in the earlier dev-loop tool; pi was deferred earlier)?
- [ ] Who may approve grants in a shared deployment: the operator only, or named reviewers per profile?
- [ ] Is the sandbox for agents (a Lima VM, a dedicated Seatbelt user) a plugin kind of its own?
