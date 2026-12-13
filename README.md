# rita

rita is a control plane for AI coding agents: it sits above tools such as Claude Code and decides what an agent may do, records what it did, and routes work to the right model. It is a small Rust core plus plugins, designed to run on a laptop, a single machine or a k3s cluster (k3s is a small Kubernetes).

![Ways in, the core and plugins, with one request travelling through](docs/diagrams/overview.svg)

The name is RITA, "Route, Inspect, Trust, Audit", said "rita", after the Sanskrit *ṛta*: the order that keeps things running true. It also reads "RITA Is Tethering Agents". The command is `rita`. More in [naming](docs/guide/naming.md).

## Ways in

All of these reach the same core, so the same rules apply whichever you use.

- **Claude Code.** A plugin in `plugins/claude-code/` sends every prompt and tool call through rita: `claude --plugin-dir plugins/claude-code`. Hooks work today; skills and slash commands are planned. rita will also launch Claude Code as a worker. See [using rita from Claude Code](docs/guide/claude-code.md).
- **The `rita` CLI.** Start and stop the core, inspect rules and costs, approve grants, scaffold and test plugins.
- **The console.** A web page for activity and approvals, served only on `127.0.0.1` or (planned) a tailnet address, which is an address on your private Tailscale network. Any other address is refused at startup. Today it is a skeleton.
- **Headless agents.** Agents with no terminal attached, such as an on-call watch (planned). Any other agent can already call `rita hook` or `rita gate`. See [agents](docs/guide/agents.md).

## Install

On Linux (x86_64, arm64) or macOS (Apple silicon), with `curl`, `tar` and `python3`:

```sh
curl -fsSL https://raw.githubusercontent.com/alexjpaz/rita/main/install.sh | bash               # stable
curl -fsSL https://raw.githubusercontent.com/alexjpaz/rita/main/install.sh | CHANNEL=beta bash  # latest main
rita --version
```

It unpacks to `~/.local/opt/rita`, links `~/.local/bin/rita` (and says so if that is not on your
`PATH`), and checks the download's sha256. Run it again to update; `VERSION=v0.3.0` pins a release.

| Channel | What |
| --- | --- |
| stable | tagged releases `vX.Y.Z` |
| beta | every commit on `main` that passes CI, replaced on each commit |

Each release also carries the Python SDK as a wheel (`rita_sdk-<version>-py3-none-any.whl`).
Your own profiles and plugins live outside the install: `~/.config/rita/{profiles,plugins}`, or any
directories on `RITA_PROFILE_PATH` and `RITA_PLUGIN_PATH`; a profile there can `extends = "default"`.
`rita paths` shows where everything is. In another repository's CI:

```yaml
- uses: alexjpaz/rita/.github/actions/setup-rita@main
  with:
    channel: beta   # or stable, or version: v0.3.0
```

## Quick start

```sh
make setup                  # check the toolchain; no credentials, no cluster
make build && export PATH="$PWD/target/release:$PATH"
rita dev                    # run rita on this checkout; rules and plugins reload on save
rita plugin new guard foo   # scaffold a plugin with a passing test and a failing-on-purpose test
rita test foo               # run that plugin's tests
make check                  # everything CI runs
```

Details: [getting started](docs/guide/getting-started.md).

## What needs your approval

rita's rules can only deny. When a rule names a *grant* (a scoped, time-boxed exception), the agent is paused and you are asked instead. Approving a grant, or loosening anything that stands, needs a real terminal and an operator token that core rules keep the agent from reading, so an agent cannot approve its own request. Grants last one session or at most 8 hours, then expire. See [approvals](docs/guide/approvals.md).

![Blocked, pending, approved, expired](docs/diagrams/grant-flow.svg)

## The loop

![Prompt, route, policy, act, review, gate, record, learn](docs/diagrams/core-loop.svg)

## Status

Early. Phases 0 and 1 of seven are built on `main`: the wire protocol, the core loop (policy, grants, audit, meter), the CLI, the SDKs, three built-in guards and the Claude Code hooks. rita adds about 3 ms (p95) between a prompt and the reply, against a budget of 50 ms. Phases 2 to 6 (console, routers and metering, the dev loop and review, deployment, channels and learning) are in progress on branches and not on `main` yet. The guide marks those features "planned". [docs/status.md](docs/status.md) lists what is done and what is a stub.

## Branches and the repository

- `main` is organisation-neutral, and CI checks that.
- Organisation-specific work lives outside this repository, as an organisation module under `orgs/` in a private fork that takes `main` as its upstream. See [profiles and branches](docs/guide/profiles-and-branches.md).

## Documentation

| Page | What it covers |
| --- | --- |
| [Concepts](docs/guide/concepts.md) | The core, plugins, profiles, grants and the loop |
| [Getting started](docs/guide/getting-started.md) | From a fresh clone to a passing test |
| [Using rita from Claude Code](docs/guide/claude-code.md) | The plugin, what you will see, answering an ask |
| [Approvals](docs/guide/approvals.md) | Grants, standing changes, the operator token |
| [Developing](docs/guide/developing.md) | Changing or adding things, and what each change costs |
| [Diagrams](docs/guide/diagrams.md) | All seventeen animated diagrams on one page |
| [All documentation](docs/README.md) | The full index: guide, reference, design RFC, glossary |
