# Deploying

The same program and the same plugins run in three modes. What changes is where data is stored, what keeps rita running, and how you reach the console.

![Local, single machine, k3s](../diagrams/deploy-modes.svg)

| | Local | Single machine | k3s |
| --- | --- | --- | --- |
| Typical host | Your laptop | One always-on box or VM | A k3s cluster (a small Kubernetes) |
| rita runs as | The CLI plus a daemon started on demand | A systemd unit | A Deployment with one replica |
| Plugins run as | Child processes | Child processes or containers | Sidecars, or Jobs for batch work |
| Store | A SQLite file | SQLite or Postgres | Postgres |
| Console reach | Loopback | Loopback and the tailnet | Loopback in the pod, exposed on the tailnet |
| Secrets | `pass` or the OS keychain | `pass` or systemd credentials | Kubernetes Secrets, mounted read-only |
| Starts from | `rita up` | `deploy/single/` | `deploy/k3s/` |
| State | Built, with SQLite | Planned (phase 5) | Planned (phase 5) |

## Local

```sh
rita up       # start the daemon; returns once it answers
rita down     # stop it
```

With the daemon stopped, the hooks still enforce the core rules themselves. The daemon listens on a Unix socket, never a TCP port. Secrets come from environment variables today; the `pass` backend is written but untested.

## Single machine

Planned (phase 5): an install script in `deploy/single/` sets rita up as a service with a locked-down unit (no root, read-only system). Agents on other devices can report to this one instance, which then shows the whole fleet.

## k3s

Planned (phase 5): manifests in `deploy/k3s/` run rita in a restricted namespace with network access denied by default. No image registry is needed. Deploying to a cluster needs an explicit confirmation, and rita will be able to deploy itself with `rita deploy k3s --target <name>`.

## The console is never public

This rule is enforced in code, in every mode:

- The console binds to `127.0.0.1` by default. The only other address it accepts is the machine's tailnet address (its address on your private Tailscale network).
- `0.0.0.0`, a LAN address or a public address is a startup error. There is no flag to override it.
- On the tailnet, each caller is identified and checked against a list of allowed users (planned, phase 2).
- In k3s there is no Ingress and no LoadBalancer.
- Channels such as Slack and Discord make outbound connections only. They never open a listening port.

Today `rita console` serves on `127.0.0.1:7482` only, checks the request origin, and has no pages yet. The tailnet address is planned (phase 2). See [status.md](../status.md).

## Without a control plane

A device that cannot reach a shared instance still enforces core and profile rules locally. The session keeps working; only the shared view is missing.
