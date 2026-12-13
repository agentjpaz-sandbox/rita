# deploy/k3s

Manifests for rita on a k3s cluster. **Beyond version 1: k3s was dropped from version 1.** These
files are kept, fake-tested only and off by default. No test applies them to a cluster, and the
phase 5 k3s gate is **not met**.

| Path | What |
| --- | --- |
| `base/` | namespace, PriorityClass, default-deny NetworkPolicy, ServiceAccount (no token), ConfigMap (profile), PersistentVolumeClaim (state), Deployment (daemon and console, console on the pod's loopback) |
| `components/runner/` | the scratch namespace for the k3s provider's scratch pods |
| `components/tailscale-sidecar/` | optional sidecar to reach the console over a tailnet. **Never applied anywhere**; its environment variable names are from memory |
| `overlays/local/`, `overlays/example/` | base plus the runner; a starting point for a real overlay |
| `load-image.sh` | import a locally built image into k3s's containerd |

There is no Service, no Ingress and no LoadBalancer, and there must never be one: the console
listens on `127.0.0.1` inside the pod and is reached with `kubectl port-forward` (or the sidecar).
`deploy/tests/test_deploy.py` fails if an Ingress, a LoadBalancer or NodePort Service, `hostNetwork`
or a bind to every interface appears; it is seeded with a manifest that has one.

`rita deploy k3s --target <t>` applies an overlay through the [`k3s`](../../plugins/k3s/README.md)
provider. It is tested only against a fake `kubectl` (`tests/e2e/scenarios/51-infra-verbs`).

## The one real run (by hand, not repeatable from the tests)

Before k3s was dropped, `overlays/local` was applied once to k3s v1.31.5 running in a Docker
container on the build machine, through the k3s provider run standalone. That was before the
provider's write gate moved to `grants.check`, so the gate as it is now has not met a real cluster.

What ran: `plan` (client-side dry run, because the plan creates its own namespace); `apply` on a
target without the `dev` tag was refused; a wrong `plan_hash` was refused; `apply` created 13
objects and the rollout finished; a second `plan` was clean (server-side dry run); `list`, `status`
(1/1 ready), `verify` (4 post-conditions), `logs` and `exec` (uid 65532) ran; `scale` to 2 was
refused; `cost` was errored (no Metrics API). A scratch pod returned exit 0, exit 3, a deadline
(124) and a missing image (2, naming the image), had no ServiceAccount token, and was deleted each
time. From another pod, the rita pod's port 7482 refused connections; through `kubectl
port-forward`, `/healthz` answered with `"bind":"127.0.0.1:7482"`.

Not verified in that run: NetworkPolicy enforcement, the tailscale sidecar, anything on a
multi-node or remote cluster, an upgrade, and the PVC surviving a node restart.

What the build machine needed (none of it is in the manifests):

- The sandbox had no `CAP_SYS_RESOURCE`, so runc could not set a negative `oom_score_adj` and every
  pod sandbox failed. Fix used: `restrict_oom_score_adj = true` under
  `[plugins."io.containerd.grpc.v1.cri"]` in k3s's `config.toml.tmpl`.
- The node could not pull images (its traffic went through a proxy whose CA it did not trust).
  Images were pulled on the host and imported:
  `docker save --platform linux/amd64 IMG | docker exec -i NODE ctr -n k8s.io images import --platform linux/amd64 -`.
  That included the pause, coredns, local-path-provisioner and busybox helper images.
