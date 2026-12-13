# deploy/single

rita on one machine: the daemon and the console as two supervised processes, state in one
directory, the console on `127.0.0.1:7482` only. Two ways to run it; both use the SQLite store
(the Postgres store is still a stub, so this is one machine and one operator group, not a shared
multi-writer service).

| File | What |
| --- | --- |
| `rita.service`, `rita-console.service` | systemd system units: `rita up --foreground` and `rita console --bind 127.0.0.1:7482`, as the system user `rita`, state in `/var/lib/rita`, hardened (no new privileges, read-only system, private tmp) |
| `compose.yaml`, `Dockerfile` | the same two processes as containers: host network namespace, no `ports:`, non-root (65532), read-only root, all capabilities dropped, state in the named volume `rita-state` |
| `profile/profile.toml` | the profile the instance runs (`permission-floor` and `gitguard`, both required) |
| `install.sh` | `./install.sh` (systemd, needs root), `./install.sh --compose`, or `./install.sh --image` (build `rita:dev` only) |
| `tailscale-serve.md` | reaching the console from another device without rita listening on anything but loopback |

## Deploy through rita

```sh
RITA_BIN=target/release/rita deploy/single/install.sh --image     # build the image rita:dev
rita deploy single --target box --plan                             # render and show; changes nothing
rita deploy single --target box                                    # plan, apply with the plan's hash, verify
```

`box` is a target of the [`compose`](../../plugins/compose/README.md) provider in the active profile.
Each step is an audited invoke. Unless the target is tagged `dev`, the apply stops with exit 3 and
names the grant the operator must approve (`rita grant approve <id>` in their own terminal); run
the command again afterwards. A compose file that publishes a port or asks for privileges is
flagged by the plan and refused by the apply.

## Why there is no published port

rita refuses to bind anything but loopback. A published port would need the process to listen on
the container's address, so the containers share the host's network namespace instead and the
console is on the host's loopback. `deploy/tests/test_deploy.py` fails if `ports:`, a bind to every
interface, a missing hardening line or a root user appears here.

## What has been run

- `deploy/tests/test_deploy.py` (static checks, in `make test`).
- e2e in "single" mode (`tests/e2e/run.py --deploy single`, in `make e2e`): every scenario runs
  against a daemon started with the `ExecStart` line and `Environment` of `rita.service`, as a
  supervised foreground process with its paths moved into a throwaway directory. This proves the
  command line and environment the unit uses. It does **not** run under systemd, so the unit's
  sandboxing directives, the `rita` user and `install.sh` are not exercised.
- By hand, once, on Docker 29.9 with Compose v5.7 (not repeated by any test):
  `install.sh --image`, then `rita deploy single` against the real Docker daemon. With the target
  tagged `prod` the apply was refused with exit 3 and nothing started. Tagged `dev`: both services
  came up healthy (`up -d --wait`), and three post-conditions held (services healthy;
  `http://127.0.0.1:7482/healthz` answered `"ok":true`; `rita audit verify` inside the daemon
  container). A second deploy changed nothing. `logs`, `exec` (ran as uid 65532), `restart` and
  `scale` 0/1 ran; `verify` failed while the console was stopped; `destroy` asked for its own
  grant. In an earlier run of the same files, connections to port 7482 on the machine's
  non-loopback addresses were refused, and the audit chain verified after a restart.
- `systemd-analyze verify` on both units reported only that `/usr/local/bin/rita` does not exist on
  the build machine. **The units have never been started by systemd.**

## Not done

- A run under real systemd, and `install.sh` in systemd mode.
- Upgrades, backup and restore of `/var/lib/rita` or the volume.
- Any login for the console: it has loopback bind and origin checks only.
