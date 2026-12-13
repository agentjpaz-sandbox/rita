# fly

The `infra` provider for Fly.io apps and Machines, with a reaper for expired batch Machines. It
builds `fly` (flyctl) command lines. Contract: [`../fake-infra/CONTRACT.md`](../fake-infra/CONTRACT.md).
Agent-facing text: [`skill/SKILL.md`](skill/SKILL.md).

## Status: beyond version 1

**Fake-tested only and off by default**: no shipped profile enables this plugin.

## Nothing here has run against Fly

There was no flyctl binary and no network path to Fly where this was written. Every command line
below was typed from memory and is **UNVERIFIED**. The tests pin the argv this plugin builds
against a fake `fly`; they do not show that flyctl accepts it. Before first use: check each row
against `fly <command> --help`, pin a flyctl version, and record real outputs as fixtures.

| Verb | Command (each followed by `-a <app>`) | Unverified |
| --- | --- | --- |
| `list` | `fly machine list --json` | `--json`; the JSON field names read (`id`, `state`, `region`, `created_at`, `config.guest.cpu_kind`, `config.guest.cpus`, `config.metadata`, `checks[].status`) |
| `list` | `fly volumes list --json` | `--json` |
| `status` | `fly status --json` | `--json` |
| `status` | `fly machine status <id>` | subcommand form |
| `logs` | `fly logs --no-tail [--machine <id>]` | `--no-tail`, `--machine` |
| `plan` (deploy) | `fly config validate -c <fly.toml>` | `-c`; that `-a` is accepted here |
| `plan` (deploy) | `fly config show` | that it prints JSON |
| `plan` (batch) | none (prints the `apply` command) | |
| `apply` (deploy) | `fly deploy -c <fly.toml> --ha=false` | `--ha=false` |
| `apply` (batch) | `fly machine run <image> --rm --restart no --vm-size <s> --region <r> --metadata rita_ttl=<sec> --name <n> -a <app> [-- argv]` | `--rm`, `--restart no`, `--vm-size`, `--metadata`, `--name`; that `-a` may precede `--` |
| `exec` | `fly machine exec <id> "<quoted argv>"` | that the command is one quoted argument |
| `scale` | `fly scale count <n> --yes` | `--yes` |
| `scale` | `fly scale vm <size>` | |
| `restart` | `fly machine restart <id>` | |
| `destroy` | `fly machine destroy <id> --force` | `--force` |
| `destroy` | `fly volumes destroy <id> --yes` | `--yes` |
| `reap` | `fly machine destroy <id> --force` per expired Machine | as above |

Also unverified: the environment variable `FLY_API_TOKEN` (and `FLY_NO_UPDATE_CHECK`), and every
figure in `prices.json`, which is dated and says so. `cost` labels its output an estimate.

Never issued: `fly apps destroy`, `fly apps restart`, a token in argv.

## Raw `fly` from the agent

Enabling this provider also loads `policy/raw-fly.json` (the plugin policy layer, listed under
`[policy]` in `plugin.toml`; it holds with the daemon down too). A Bash call that runs a write
through `fly` or `flyctl` becomes an ask for the grant `raw-fly`, and its reason names this provider's verbs
to use instead. Reads are not blocked. The rule matches the program that runs (rita's `argv`
field: wrappers such as `env`, `cd ... &&` and `bash -c` are looked through), not text that mentions
it. Red tests: `scenarios/raw-fly-write.json` and `raw-fly-read.json`, `tests/test_raw_policy.py`,
and e2e `95-infra-raw-guards`. The provider's own `fly` calls are not tool calls and are not
affected.

## Actions

The eleven contract verbs, plus `reap_plan` (read) and `reap` (write). No events.

```toml
[plugins]
enable = ["fly"]
[switches]
fly = "enforce"

[config.fly.targets.batch]
kind = "fly"
tags = ["dev"]
app = "example-batch"
credential = "fly-token"            # secret RITA_SECRET_FLY_TOKEN; or token_file = "/path" (0600)
max_count = 1
allowed_sizes = ["shared-cpu-1x"]
ttl_grace_s = 300                   # at least 60
stopped_max_s = 600
verify = [{ name = "healthy", kind = "checks_passing" }]
```

```sh
rita plugin invoke fly plan --args '{"target": "batch", "batch": {"image": "registry.example.com/job:1",
  "vm_size": "shared-cpu-1x", "region": "ams", "ttl_seconds": 900, "name": "job-1"}}'
```

A batch Machine is refused without `ttl_seconds`, and auto-destroy (`--rm`) cannot be turned off.
The reaper destroys only Machines that carry the `rita_ttl` metadata this plugin sets and are past
it plus the grace period, or stopped longer than `stopped_max_s`. A Machine without the metadata
is reported, never destroyed.

## Test

```sh
target/release/rita test fly               # 17 unit tests against a fake fly, 2 scenarios
```

## Not built

- The Machines HTTP API; everything goes through the CLI.
- App-wide restart, secrets, volume creation.
- `rita deploy` to Fly: there is no long-running Fly layout under `deploy/`.
- The `pre_tool` guard for raw `fly`/`flyctl` commands.
