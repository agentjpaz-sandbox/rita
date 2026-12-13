# compose

The `infra` provider for one machine running Docker Compose. It is what `rita deploy single` goes
through. It builds `docker compose` command lines and reads the results. Contract:
[`../fake-infra/CONTRACT.md`](../fake-infra/CONTRACT.md).

Off by default: no shipped profile enables it. Enable it in the profile of the instance that does
the deploying.

## Raw `docker` from the agent

Enabling this provider also loads `policy/raw-docker.json` (the plugin policy layer, listed under
`[policy]` in `plugin.toml`; it holds with the daemon down too). A Bash call that runs a write
through `docker`, `docker compose` or `docker-compose` becomes an ask for the grant `raw-docker`, and its reason names this provider's verbs
to use instead. Reads are not blocked. The rule matches the program that runs (rita's `argv`
field: wrappers such as `env`, `cd ... &&` and `bash -c` are looked through), not text that mentions
it. Red tests: `scenarios/raw-docker-write.json` and `raw-docker-read.json`, `tests/test_raw_policy.py`,
and e2e `95-infra-raw-guards`. The provider's own `docker` calls are not tool calls and are not
affected.

## Actions

The eleven contract verbs. No events. Every command starts `docker compose -p <project>`.

| Verb | Command | Notes |
| --- | --- | --- |
| `list` | `ps --all --format json` | |
| `status` | `ps --all --format json` | errored unless the service is running and healthy (or has no health check) |
| `logs` | `logs --no-color --tail <n> <service>` | `tail` 1 to 500; output is clipped, not masked |
| `plan` | `-f <dir>/compose.yaml config`, `ps`, `config --services` | `plan_hash` is the SHA-256 of the rendered file. Flags a published port, `privileged`, `cap_add`, the Docker socket |
| `apply` | `-f <dir>/compose.yaml up -d --wait --wait-timeout <n>` | needs the `plan_hash`; refuses a flagged file (`forbidden`) |
| `exec` | `exec -T <service> <argv...>` | argv array only |
| `scale` | `stop <service>` (0) or `start <service>` (1) | more than 1 is `bound_exceeded`: one SQLite store |
| `restart` | `restart <service>` | |
| `destroy` | `rm --stop --force <service>` | the container only; volumes are kept |
| `cost` | none | always errored: resource use is not measured, and an unknown is not reported as zero |
| `verify` | per check | `healthy` (all services running and healthy), `exec` (`exec -T`), `http` (only `http://127.0.0.1:<port>/...`, body must contain `contains`) |

Never issued: `down`, `-v`/`--volumes`, `--remove-orphans`, `prune`. The state volume holds the audit record.

Compose has no dry-run diff. A plan lists the services that are not running; `apply` recreates only
the services whose configuration changed, and running it again on an unchanged file changes nothing.

## A target

```toml
[plugins]
enable = ["compose"]
[switches]
compose = "enforce"

[config.compose.targets.box]
kind = "compose"
tags = ["prod"]            # no "dev" tag: apply, exec, scale and restart need the grant infra:box
project = "rita"           # required; the ambient project is never used
wait_timeout_s = 120
verify = [
  { name = "healthy", kind = "healthy" },
  { name = "console", kind = "http", url = "http://127.0.0.1:7482/healthz", contains = "\"ok\":true" },
  { name = "audit", kind = "exec", service = "daemon", argv = ["rita", "audit", "verify"] },
]
```

Optional: `dir` (absolute path of the directory holding `compose.yaml`, when the call passes none)
and `docker` (path of the binary). The provider talks to the local Docker daemon as the user rita
runs as; it has no remote mode and holds no credential.

## Test

```sh
target/release/rita test compose           # 13 unit tests against a fake docker, 2 scenarios
tests/e2e/run.py 50-deploy-single          # `rita deploy single` through the real binary and a fake docker
```

Checked by hand once against Docker 29 with the compose plugin, using `deploy/single`: see
[`deploy/single/README.md`](../../deploy/single/README.md). No test in `make check` starts a container.

## Not built

- Resource use (`cost`).
- Building the image: `deploy/single/install.sh --image` does that before the first deploy.
- The render is scanned with patterns, not parsed as YAML (standard library only).
