---
name: k3s
description: Run and manage local and remote k3s clusters through rita's infra verbs (plan, apply, status, logs, scale, restart, destroy, verify) and run checks in scratch pods. Use for any Kubernetes work on a k3s target instead of raw kubectl.
---

# Managing k3s through rita

You do not run `kubectl`, `helm` or `k3s` yourself. You call the `k3s` plugin's actions; rita applies policy, asks the operator when a grant is needed, and audits every call.

```sh
rita plugin invoke k3s <action> --args '{"target": "<name>", ...}'
```

A **target** is a named cluster entry in the profile (context, namespace allowlist, tags such as `dev` or `prod`, bounds). No target, no call. Never guess a target name: run `list` on the one you were given.

## Know the deployment before you change it

Read state from the cluster, not from memory or an old transcript.

| Action | Args | Gives you |
| --- | --- | --- |
| `list` | `namespace?` | workloads and pods in the namespace |
| `status` | `resource` | replicas, conditions, restarts, rollout state, last events |
| `logs` | `resource`, `container?`, `tail?` (max 500), `since?` | a bounded log tail |
| `cost` | | CPU and memory in use, quota, volumes (not money) |
| `plan` | `dir` (absolute kustomize directory) | the diff, a `plan_hash`, and `flags` |
| `verify` | | runs the target's registered post-conditions |

These never need a grant. `plan` is always safe: it renders, diffs against the server and does a dry run.

## Changing things

| Action | Args | Policy |
| --- | --- | --- |
| `apply` | `dir`, `plan_hash` | asks (grant `infra:<target>`) |
| `exec` | `resource`, `container?`, `argv` (array) | asks |
| `scale` | `resource`, `replicas` | asks; allowed on `dev` targets; bounded by `max_replicas` |
| `restart` | `resource` | asks; allowed on `dev` targets |
| `destroy` | `resource` | denied unless a grant names the exact resource |
| `run` | `image`, `argv`, `source_dir?`, `timeout_seconds?` | a scratch pod; asks on non-dev targets |

The order is always: `plan`, read the diff, `apply` with that `plan_hash`, then `verify`.

- `apply` refuses with `plan_changed` if the directory no longer renders to what was planned. Plan again; do not retry the old hash.
- `flags` in a plan names anything public or privileged (`Ingress`, `LoadBalancer`, `NodePort`, `hostNetwork`, `hostPort`, `privileged`). rita workloads are reached over the tailnet. A flagged plan is refused at `apply`; remove the cause, do not look for a way round.
- A rollout that does not finish makes `apply` `errored`, even though the objects were accepted. Read `status` and `logs`.
- "The pod is Running" is not a post-condition. `verify` is the evidence; if it says nothing is registered, say so instead of claiming success.

## Reading a refusal

- `grant_required`: the message names the grant, for example `infra:prodlike` or `infra:prodlike:destroy:deployment/web`. Only the operator can approve it. Tell them what you want to do and why, then wait. Do not try another route (raw `kubectl`, a different target, editing the grant store): those are denied and audited.
- `bound_exceeded`: the target caps this (replicas). Ask the operator to change the target, not the request.
- `forbidden`: outside the target's namespace allowlist, a kind this verb never touches (a namespace, a node), or a public flag.
- `state: errored`: the backend failed. The summary carries the exit code and stderr. A missing `kubectl` or a missing metrics API is `errored`, never a pass and never zero.

## When a rollout fails

| Symptom in `status` / `logs` | Usual cause | Next step |
| --- | --- | --- |
| `ErrImageNeverPull`, `ImagePullBackOff` | image not on the node | load it (`deploy/k3s/load-image.sh`), then `restart` |
| `CrashLoopBackOff` | the process exits | `logs` with the container name |
| `OOMKilled` | memory limit too low | change the limit in the manifests, `plan`, `apply` |
| `Pending` | no volume, quota, or no node fits | `status` events name which |

## Scratch pods

`run` executes one argv in a throwaway pod in the target's scratch namespace: non-root, read-only root, no capabilities, no service-account token, no network egress, image must already be on the node. The source directory is snapshotted (512 KiB compressed at most; `.git`, `.ssh`, `.kube` and similar are left out). The result is the command's exit code and the last log lines; a deadline is exit 124. The pod and its ConfigMap are always deleted; if cleanup fails the result is a failure.

## Local clusters

A local single-node k3s (k3s in Docker) is a target like any other, tagged `dev`. Bringing one up and importing images is described in `deploy/k3s/README.md`; installing, upgrading or resetting k3s itself is an operator task, not an action here.
