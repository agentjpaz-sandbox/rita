# Glossary

One line each. Links go to the page that explains the term.

| Term | Meaning |
| --- | --- |
| Adapter | A plugin that translates one agent's hooks into rita events and back. See [plugins](plugins.md) |
| Agent | A named role: purpose, triggers, skills, model, policy scope, budget. See [agents](agents.md) |
| Ask | What a deny becomes when its rule names a grant: the call pauses and the operator is asked |
| Audit | The append-only record of every decision, grant and model call |
| Built-in | A plugin compiled into rita; the fastest tier |
| Channel | A plugin that carries notices and asks to chat, outbound only (planned) |
| Console | rita's web page for activity and approvals, on loopback or the tailnet only. See [deploying](deploying.md) |
| Control plane | The layer above agent runtimes that decides, records and routes. rita is one |
| Core | The small Rust program: policy, grants, audit, meter, secrets, plugin host. See [concepts](concepts.md) |
| Daemon | The long-running rita process that hooks talk to over a local socket |
| Deny | A refusal. It comes with a reason and a fix |
| Dial | A named preset over ordinary settings, such as how strict the guardrails are |
| Event | Something an agent does that rita sees: session start, prompt, before a tool, after a tool, session end |
| Fake model | A scripted stand-in for a real model, used by tests; free and repeatable |
| Gate | A check that decides whether a change may merge (planned). Also `rita gate`, which asks whether a command may run |
| Grant | A scoped, time-boxed exception that only the operator can approve. See [approvals](approvals.md) |
| Guard | A plugin that can block a prompt or tool call |
| Handle | The name of a secret. Plugins and profiles hold handles, never values |
| Harness | The agent runtime below rita, such as Claude Code. Not a name for rita |
| Headless | Running with no terminal attached |
| Hook | A command an agent runtime runs at a fixed point, such as before each tool call |
| Layer | One level of settings: core, profile, device. Lower layers can only tighten |
| Loopback | The address `127.0.0.1`: reachable only from the same machine |
| k3s | A small Kubernetes distribution |
| Manifest | `plugin.toml`: what a plugin is, needs and costs |
| Meter | The part of the core that counts cost: model spend and each plugin's time and memory |
| On demand | A plugin started when needed and stopped when idle |
| Operator | The person responsible for a rita instance |
| Operator token | A secret the agent cannot read, needed to approve a grant or loosen anything |
| Org module | One organisation's profiles, policy, skills and targets, kept off `main`. See [profiles and branches](profiles-and-branches.md) |
| Plugin | Anything loaded through the plugin contract. See [plugins](plugins.md) |
| Policy | The deny-only rules, applied in layers |
| Profile | A file that says which plugins, rules and dial settings apply |
| Receipt | A signed record that a decision or review was made on exact content |
| Required | A plugin whose failure counts as a deny instead of "no opinion" |
| Router | A plugin that suggests which model should do the work |
| Scenario | A scripted test of a whole task, run against the fake model |
| Shadow | A feature that runs and is recorded but changes nothing yet |
| Skill | Instructions for an agent, with optional tools |
| Standing change | A lasting change to what is enforced, as opposed to a temporary grant |
| Tailnet | A private Tailscale network; the only non-loopback place the console may be served |
| Target | A named machine, cluster or cloud app that rita can deploy to or manage |
| Theme | A display-only set of alternative names. See [naming](naming.md) |
| Warm | A plugin process rita keeps running |
| Wire protocol | The JSON-lines contract between the core and plugins |
