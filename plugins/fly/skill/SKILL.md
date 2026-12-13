---
name: fly
description: Run and manage Fly.io apps and Machines through rita's infra verbs (plan, apply, status, logs, scale, restart, destroy, cost, reap). Use for any Fly work on a fly target instead of running fly or flyctl directly.
---

# Managing Fly Machines through rita

You do not run `fly` or `flyctl` yourself. You call the `fly` plugin's actions; rita applies policy, asks the operator when a grant is needed, and audits every call.

```sh
rita plugin invoke fly <action> --args '{"target": "<name>", ...}'
```

A **target** is one Fly app named in the profile, with a token handle, tags (`dev`, `prod`) and bounds (`max_count`, `allowed_sizes`). The token is never shown to you and never appears in a command line. No target, no call.

## Reading state

| Action | Args | Gives you |
| --- | --- | --- |
| `list` | | Machines (id, state, region, size) and volumes |
| `status` | `resource?` (`machine/<id>`) | app status, or one Machine's |
| `logs` | `resource?`, `tail?` (max 500) | a bounded log tail |
| `cost` | | an hourly estimate from a dated price table |
| `plan` | `config` (absolute `fly.toml`) or `batch` | what `apply` would do, and a `plan_hash` |
| `verify` | | the target's registered post-conditions |
| `reap_plan` | | which Machines the reaper would destroy |

These never need a grant and change nothing. Fly has no server-side dry run: a deploy `plan` validates the config and compares it with what is deployed; a batch `plan` prints the exact command and its price estimate.

`cost` is an estimate and says so, with the table's date. A Machine size missing from the table makes `cost` `errored`; an unknown price is never reported as zero.

## Changing things

| Action | Args | Policy |
| --- | --- | --- |
| `apply` | `config` or `batch`, plus `plan_hash` | asks (grant `infra:<target>`) |
| `exec` | `resource`, `argv` (array) | asks |
| `scale` | `count` or `vm_size` | asks; allowed on `dev` targets; bounded |
| `restart` | `resource` (`machine/<id>`) | asks; allowed on `dev` targets |
| `destroy` | `resource` (`machine/<id>` or `volume/<id>`) | denied unless a grant names the exact resource |
| `reap` | | destroys expired batch Machines; asks on non-dev targets |

The order is always `plan`, read it, `apply` with that `plan_hash`, then `verify`. `apply` refuses with `plan_changed` if the input changed after the plan.

The app itself is never destroyed or restarted as a whole through these actions.

## Batch Machines

A batch is one Machine that runs a command and removes itself:

```json
{"target": "batch-dev", "batch": {"image": "registry.example.com/job:1", "vm_size": "shared-cpu-1x",
  "region": "ams", "ttl_seconds": 900, "name": "job-1", "argv": ["sh", "-c", "run"]}}
```

- `ttl_seconds` is required and auto-destroy cannot be turned off. A batch without a lifetime is refused.
- `vm_size` must be in the target's `allowed_sizes`.
- Pass inputs and outputs as presigned URLs in `argv`. Never put a secret in `argv` or the image.

## The reaper

Batch Machines carry their lifetime as metadata. `reap_plan` lists Machines that are past that lifetime plus a grace period, or stopped for too long. `reap` destroys exactly those. A Machine without the metadata is reported and left alone: it is not ours to remove. To remove one of those, ask for `destroy` on its exact id.

## Reading a refusal

- `grant_required`: the message names the grant, for example `infra:fly-prod` or `infra:fly-prod:destroy:machine/148e...`. Only the operator can approve it. Say what you want to do and why, then wait. Running `fly` directly instead is denied and audited.
- `bound_exceeded`: the count or size is above what the target allows. Ask the operator to change the target.
- `forbidden`: a batch with no lifetime, a `fly.toml` for a different app, or a resource kind these actions never touch.
- `state: errored`: the Fly CLI failed. The summary carries its exit code and message. A missing CLI is `errored`, never a pass.

## Before you rely on it

The CLI flags this plugin uses have not been checked against an installed Fly CLI. If an action fails with a usage error from `fly`, report the exact message; do not work around it with a raw command.
