# agents

An agent is one file, `agents/<id>.toml`: a purpose bound to triggers, skills, a model alias, a
policy scope, a budget and a place to report. This plugin validates that file, turns it into what
a headless agent needs, scaffolds new ones and tests one against a fake model. Python 3.13,
standard library only (`tomllib`).

## The format

```toml
[agent]
id = "on-call"                    # must match the file name
extends = "sre"                   # optional parent; a child can only narrow
purpose = "..."
model = "alias:triage"            # always an alias; the profile binds it
profile = "default"

[triggers]                        # at least one
loop = "loops/on-call-sentinel.json"   # loop-spec/v1, inside agents/
events = ["alert.fired"]
schedule = "*/5 * * * *"

[skills]
use = ["signals:read", "infra:status"]   # <plugin> or <plugin>:<action>
drop = []                                # with extends: inherited skills to give up

[plugins]
use = ["signals", "infra"]

[policy]
scope = "read-only"               # read-only | propose | write
grants = ["infra:restart"]        # writes it may ASK for; it never holds them
pregrant = ["infra:restart@dev"]  # the operator's standing yes, per target; never a production target
deny = ["infra:destroy"]
isolation = "shared"              # or fresh-context
masking = "off"                   # or required

[budget]                          # usd_per_day or usd_per_run is required
usd_per_day = 5
usd_per_run = 0.5
max_turns = 30

[report]
channel = "slack:#on-call"        # required: where it escalates
ledger = "findings/on-call/"
```

Rules the validator enforces (each has a test that sees it fail):

- Unknown tables and keys are errors. A misspelt restriction must not vanish.
- `model` is an alias, never a model name.
- An agent needs a trigger, a skill, a budget and a channel, or it is refused.
- With scope `read-only` or `propose`, a skill that changes things (`apply`, `restart`, `merge`,
  ...) is an error; it belongs under `grants`. A grant may not also be a skill. A used skill may
  not also be denied.
- A pre-grant must name a grant the agent has, and may not name `prod`, `production` or `live`.
  At run time a pre-grant is ignored for any target the profile classes as production, whatever
  the target is called.
- `review:run` requires `isolation = "fresh-context"` and denies of `forge:merge` and
  `forge:approve`. `feedback:read` requires `masking = "required"`.
- With `extends`: scope, grants, pre-grants and budget may only narrow; denies accumulate;
  isolation and masking cannot be relaxed. Cycles and missing parents are errors.

## What is generated

`generate <id>` gives, from the one file:

- `headless.json`: `profile`, `plugins` (declared, plus the provider of every skill and grant,
  the channel, `mask` when masking is required, `loop` when it has a loop trigger), `triggers`
  (`events`, `loop`, `schedule`), `tools` (`allow`, `ask`, `pregranted`, `deny`), `policy`,
  `budget`, `escalation.channel`, `report`, `source_sha256`.
- `subagent.md`: a Claude Code subagent (read tools only unless the scope is `write`).
- `router.json`: the router's specialist entry.

`generate.decide(bundle, tool, target, target_class, active_grants)` is the allow / ask / deny
rule the bundle implies. Deny wins; a write is never allowed without a grant.

## Commands

```sh
rita agent new <id> [--from <existing id>] [--skill]
rita agent test <id> [--json]          # against the fake model; exit 1 unless something passed and nothing failed
rita agent validate [id ...]
rita agent start <id> [--backend fake|command|claude] [--every 5m] [--input signals=FILE ...]
                       [--script FILE] [--command ARGV...] [--claude-bin P] [--model M] [--timeout 10m] [--backoff 30s]
rita agent stop <id>                   # no further runs; a run in flight is ended
rita agent status <id> [--json]        # schedule, last run, spend today, open grant requests
rita agent runs <id> [--json] [-n N]   # run records with their findings and proposals
rita agent emit <event> [--payload JSON]   # e.g. alert.fired, feedback.received
rita agent list [--json]
```

`rita agent` runs `python3 -m agentdef` in this directory (which also has `generate <id> [--out DIR]`).
Definitions are read from `agents/` in the checkout, or `RITA_AGENTS_PATH`.

The same logic is the plugin's actions (`main.py`, over the SDK): `list`, `validate`, `generate`,
`new`, `test`, `start`, `stop`. Enabled in a profile they are invoked with
`rita plugin invoke agents <action> --args '{"id": "on-call"}'` and audited. A caller passes an id
(and `from`, `skill` for `new`); the directories come from `[config.agents]` (`agents_dir`) and the
core's state directory, never from the caller. A failing `test` is an error reply.

## Headless runs

`start` validates the definition and its run settings (`registry.run_config`), writes its bundle
under the state directory and puts it on the registry. The rita daemon's supervisor
(`crates/cli/src/runner.rs`) reads the registry and runs the agent on its triggers: an operator's
`--every`, else the definition's `schedule` cron or its loop's cadence (with the loop's
`min_gap_s`), and the definition's `events`, sent with `rita agent emit`. One run at a time per
agent; nothing starts an agent twice within 500 ms.

Each run is a rita session `agent-<id>-<n>`, run by `agentdef/runner.py` in a child process
(its own process group). The run host asks the supervisor before every model turn and every tool
call:

- **Budget.** `usd_per_run`, `usd_per_day` and `max_turns` from the definition. A turn that would
  pass one ends the run `budget_exhausted`. Every turn is a meter row (plugin `agents`, purpose
  `agent:<id>`), so the profile's daily budget counts it too.
- **Tools.** The bundle decides first (allowlist, denies, grants, pre-grants; production is a
  target *tag*, `production`/`prod`/`live`, whatever the target is called; an unknown target is
  denied). Then the engine decides (policy, plugins, preflight) and writes the audit row. The
  stricter answer wins. A write the agent may only ask for opens a pending grant request under the
  agent's standing session `agent-<id>` (one request, however many runs ask), audited as `ask`
  with layer `agent`; it is not performed. `rita grant approve <id>` lets later runs do it.
- **Outputs.** Findings, proposals, pages and executed writes go into the run record
  (`agent-runs/<id>/<n>` in the core store, newest 200 kept); run log in
  `state/plugins/agents/runs/<id>/`.

A run that crashes or passes its time limit is recorded and retried with a doubling backoff
(`--backoff`, capped at an hour); an event run is given up after five retries. A run cut off by
a daemon restart is recorded `interrupted` and run again when the daemon is back; the schedule
state (`agent-runner/<id>`) is in the core store, so it resumes. `stop` ends a run in flight
(recorded `stopped`).

Backends:

| Backend | What runs | Tested with |
| --- | --- | --- |
| `fake` (default) | A script of tool calls (`agents/fake/<id>.toml` or `--script`; `[model] usd_per_turn`, `crash_after_turns`) | unit tests and e2e 29-35 |
| `command` | Any program: it gets `{spec, bundle}` and speaks `call`/`turn`/`output`/`done` lines | unit tests, e2e 33 |
| `claude` | Headless Claude Code (`claude -p --output-format json --json-schema ... --plugin-dir plugins/claude-code --allowedTools Read,Grep,Glob --max-budget-usd <left>`), `RITA_AGENT_SESSION` set so its hooks land in the run's session. The context (read skills, masked) is gathered through the gate first; proposed actions in its structured output are gated like any tool call | a fake `claude` on PATH (unit tests); one real run by hand, not in CI (see `docs/status.md`) |


### The sandbox around a backend

With `[switches] sandbox = "shadow"` or `"enforce"` in the profile, the supervisor puts
`rita sandbox ... --` in front of the `command` and `claude` backends' process (`sandboxed()` in
`agentdef/runner.py` adds the prefix the supervisor built; nothing in the run host widens it).
`rita sandbox` applies Linux Landlock to itself and execs the backend; the kernel then denies what
the lexical rules cannot see (`python3 -c 'open(<operator token>)'`). Code:
`crates/cli/src/sandbox.rs`, `crates/cli/src/commands/sandbox.rs`.

| | `command` | `claude` |
| --- | --- | --- |
| Read and execute | system dirs (`/usr`, `/lib*`, `/bin`, `/sbin`, `/etc`, `/opt`, `/nix/store`), `/proc` and the resolver's `/run/systemd/resolve` read-only, the program and the absolute paths named in `argv` | the same, plus the Claude Code install directory, `plugins/claude-code` and the `rita` binary (its hooks) |
| Read and write | the worktree (`--workdir`, default where `start` ran), a private `TMPDIR` removed after the run, a few `/dev` nodes | the same, plus `~/.claude` and `~/.claude.json` (or `$CLAUDE_CONFIG_DIR`) |
| Never | the rita config and state dirs, the operator token's dir, the rest of `$HOME` | the same |
| TCP | no connect, no bind | connect to port 443 only (no host allowlist) |
| Signals | none to processes outside the sandbox (ABI 6) | the same |
| Environment | `PATH`, `HOME`, locale, `TERM`, `TZ`, `TMPDIR`, `RITA_AGENT_SESSION`, names given with `--env` | the same, plus `RITA_HOME` (hooks find the daemon's socket), `CLAUDE_CONFIG_DIR`, `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY` |

The `claude` backend reaches the daemon through its socket by path; Landlock does not cover
connecting to a named unix socket, so its hooks work (checked by hand with `claude --version` and
`rita hook` inside the sandbox). Paths under the profile's `[config.sandbox] read` / `write` are
added only after the operator approves them (`rita policy pending`, `rita policy approve`); a path
that contains or is inside the rita home or the operator token's directory is refused. Each run
writes one audit row (`event = sandbox`: mode, `landlock`, ABI, ruleset hash, outcome) before the
backend starts, and the run record carries `sandbox.mode` and any alerts. The `fake` backend is a
script inside the run host and starts no process, so there is nothing to wrap.

Even with the switch off, the run host now gets an allowlist of the daemon's environment
(`host_env` in `runner.rs`) and each backend an allowlist of the run host's (`backend_env`):
`rita agent start --env NAME` passes one more.

Limits (phase 1): no host allowlist for the `claude` backend (any host on 443), UDP is not covered,
no PID or mount namespace (the sandboxed process can still see other processes in `/proc` and can
talk to the daemon's socket like any local process), and an interactive Claude Code session is not
sandboxed by this at all. A real `claude` run under the sandbox has not been made yet: if Claude
Code needs to write anything in `$HOME` beyond `~/.claude*`, it fails there.

`new` writes `agents/<id>.toml` (with `extends` when copying), a scenario stub in
`agents/scenarios/<id>.toml` and, with `--skill`, `agents/skills/<id>/SKILL.md`. It refuses to
overwrite and removes what it wrote if the result does not validate.

`test` runs the scenarios in `agents/scenarios/<id>.toml`, and those of every ancestor, against a
fake model: a script of tool calls. The harness decides each call from the generated bundle, runs
allowed calls against fake providers, counts spend against the budget and compares what happened
with `[scenario.expect]`. A scenario is `passed`, `failed` or `stub`. A stub is a scaffolded
placeholder; it is never counted as a pass, and an agent with no passing scenario is not ok.

## Shipped agents

| Agent | Starts on | May use | May ask for | May never |
| --- | --- | --- | --- | --- |
| `on-call` | sentinel loop, `alert.fired`, `deploy.finished` | `signals:read`, `signals:triage`, `infra:list\|status\|logs` | `infra:restart`, `infra:rollback` (restart pre-granted on `dev` only) | destroy, exec, apply, merge, close its own incident |
| `improvement-advisor` | weekly schedule, `feedback.received` | `feedback:read`, `feedback:rank` (masked) | nothing | push, merge, approve, apply, restart |
| `self-reviewer` (beyond v1) | `pr.ready_requested`, `loop.stage.review` | `review:run`, `forge:read` (fresh context) | nothing | merge, approve, mark ready, push |

`on-call` and `improvement-advisor` are the first two to be built and carry the most scenarios:
on-call against an error-spike signal file and a metrics-only latency file (a page must cite signal
ids it was actually given), the advisor against a neutral feedback export, a vendor-style export
and a malformed one. `self-reviewer` is a valid, tested definition kept for later.

Input formats (`agentdef/signals.py`): `signals/v1` (metrics, errors, logs, deploys; `triage`
groups them worst first with the evidence ids) and `feedback/v1` (survey, support, replay,
funnel; `rank_feedback` gives ranked themes with the evidence ids).

## Test

```sh
target/release/rita test agents        # unit tests (which validate every agents/*.toml) and scenarios/*.json
tests/e2e/run.py agent-definitions     # `rita agent ...` through the real binary
```

59 unit tests (17 for the run host and run settings) and three scenarios; e2e 14, 29-35 and 37
(the sandbox).

## Stubbed or not done

- **Providers are fakes.** A headless run's `signals`, `feedback` and `infra` are the files given
  with `--input` (`infra` is an inventory with target tags); `infra:restart` on the fake provider
  only records that it ran. No real provider plugin exists yet.
- **Channels.** A page is stored in the run record; nothing is posted to the report channel.

- **`hotjar_stub.py` is a stub.** No network, and its input field names are illustrative, not
  checked against the vendor's export. Only its output (`feedback/v1`) is real.
- **The fake model is a script.** `test` checks what the policy lets happen; it does not test a
  model's judgement.
- **Fake providers.** `infra`, `signals`, `feedback`, `review` and the channel are fakes inside
  the harness. `signals` and `feedback` do not exist as plugins yet.
- **Masking** in the harness is a small stand-in (e-mail, phone, user id); the real masker is the
  `mask` plugin.
- **`extends = "sre"`** from the RFC's example is not used: the shipped `on-call` has no parent,
  because the SRE variant it would inherit from was not available to port.
- The loop-spec check covers only the fields an agent trigger depends on.
