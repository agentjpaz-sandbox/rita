# k3s

The `infra` provider for local and remote k3s clusters, and the scratch-pod runner. It builds
`kubectl` command lines and reads the results; it holds no cluster logic of its own. Contract:
[`../fake-infra/CONTRACT.md`](../fake-infra/CONTRACT.md). Agent-facing text: [`skill/SKILL.md`](skill/SKILL.md).

## Status: beyond version 1

k3s is **not part of version 1**. This plugin is **fake-tested only and off by default**: no shipped
profile enables it, and its tests run against a fake `kubectl`. One manual run against a real k3s
cluster was done while it was written and is recorded in [`deploy/k3s/README.md`](../../deploy/k3s/README.md);
that run is not repeated by any test and predates the `grants.check` write gate.

## Raw `kubectl` from the agent

Enabling this provider also loads `policy/raw-kubectl.json` (the plugin policy layer, listed under
`[policy]` in `plugin.toml`; it holds with the daemon down too). A Bash call that runs a write
through `kubectl` (and `k3s kubectl`) becomes an ask for the grant `raw-kubectl`, and its reason names this provider's verbs
to use instead. Reads are not blocked. The rule matches the program that runs (rita's `argv`
field: wrappers such as `env`, `cd ... &&` and `bash -c` are looked through), not text that mentions
it. Red tests: `scenarios/raw-kubectl-write.json` and `raw-kubectl-read.json`, `tests/test_raw_policy.py`,
and e2e `95-infra-raw-guards`. The provider's own `kubectl` calls are not tool calls and are not
affected.

## Actions

The eleven contract verbs, plus `run` (scratch pod). No events.

| Verb | kubectl (after `--context <ctx> --request-timeout=<n>s [-n <ns>]`) |
| --- | --- |
| `list` | `get deploy,sts,ds,cronjob,job,pod -o json` |
| `status` | `get <kind>/<name> -o json`; `rollout status ... --timeout=5s`; `get events --field-selector involvedObject.name=<name> -o json` |
| `logs` | `logs <kind>/<name> [-c c] --tail=<n> --since=<d> --limit-bytes=65536` |
| `plan` | `kubectl kustomize <dir>`, then `diff --server-side --field-manager=rita -f -` and `apply --dry-run=server --server-side --field-manager=rita -f -` |
| `apply` | `apply --server-side --field-manager=rita -f -`, then `rollout status <kind>/<name> --timeout=<t>s` per workload |
| `exec` | `exec <kind>/<name> [-c c] -- <argv...>` |
| `scale` | `scale <kind>/<name> --replicas=<n>` |
| `restart` | `rollout restart <kind>/<name>`, then `rollout status` |
| `destroy` | `delete <kind>/<name> --wait=false` |
| `cost` | `top pod --no-headers`; `get resourcequota,pvc -o json` |
| `verify` | the target's checks: `rollout`, `exec`, `no_public_exposure` |
| `run` | `create -f -`, `get pod -o json` (poll), `logs --container=ci --tail=10 --limit-bytes=16384`, `delete pod/<n> configmap/<n> --ignore-not-found=true --wait=false` |

Never issued: `--all`, `-l`, `--prune`, `--force`, `-it`, `-A`, `delete namespace`. `plan` flags
`Ingress`, `LoadBalancer`, `NodePort`, `hostNetwork`, `hostPort`, `privileged` in the render, and
`apply` refuses a flagged render unless the target lists the flag in `allow_flags`. When a plan
creates its own namespace the server cannot diff it; `plan` then says so (`first_apply`) and does a
client-side dry run.

## A target

```toml
[plugins]
enable = ["k3s"]
[switches]
k3s = "enforce"

[config.k3s.targets.lab]
kind = "k3s"
tags = ["dev"]
context = "default"                       # required; the ambient context is never used
kubeconfig_file = "/home/me/.kube/lab"    # or: credential = "kubeconfig" (secret RITA_SECRET_KUBECONFIG, written to a 0600 temp file)
namespaces = ["rita", "rita-scratch"]     # allowlist; a render or call outside it is refused
scratch_namespace = "rita-scratch"        # for `run`
max_replicas = 1
rollout_timeout_s = 120
verify = [
  { name = "rollout", kind = "rollout", resource = "deployment/rita" },
  { name = "not-public", kind = "no_public_exposure" },
]
```

```sh
rita plugin invoke k3s plan --args '{"target": "lab", "dir": "/abs/path/deploy/k3s/overlays/local"}'
rita deploy k3s --target lab          # plan, apply with the plan's hash, verify
```

## Scratch pods

`run` takes `image` (already on the node; never pulled), `argv`, optional `source_dir` and
`timeout_seconds` (1 to 1800). The directory is snapshotted into an immutable ConfigMap (512 KiB
compressed, 32 MiB unpacked; `.git`, `.ssh`, `.kube`, `.aws`, `.azure`, `.config`, `.docker` left
out; setuid stripped). The pod is non-root, read-only root, no capabilities, no service-account
token, with a deadline. The result is the `ci` container's exit code and the last ten log lines;
past the deadline is 124; a pod that ends with no exit code is 2. The pod and ConfigMap are always
deleted, and if that or the log read fails after exit 0 the result is 2.

## Test

```sh
target/release/rita test k3s               # 36 unit tests against a fake kubectl, 2 scenarios
```

The fake `kubectl` (`tests/e2e/scenarios-infra/fakes/fakecli.py`) records argv and replays canned
output. Through the real binary: `tests/e2e/run.py 51-infra-verbs`. No test runs against a real cluster.

## Not built

- The `pre_tool` guard that classifies raw `kubectl`/`helm`/`k3s` commands and points at these
  verbs. Until it exists, a profile rule must deny raw `kubectl`.
- Local lifecycle (`install`, `upgrade`, `reset` of k3s itself). `deploy/k3s/load-image.sh` covers
  image import.
- Wildcard secret names: the manifest declares one secret, `kubeconfig`. Several clusters use
  `kubeconfig_file` per target.
- `cost` reports use, not money (`usd: null`).
- The render is scanned with patterns over `kubectl kustomize` output, not parsed as YAML
  (standard library only).
