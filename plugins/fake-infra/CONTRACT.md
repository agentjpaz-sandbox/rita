# The infra provider contract

One interface for every infrastructure provider (`k3s`, `fly`, `fake-infra`, and any later one).
Policy is written against verbs and target tags, so one rule set covers them all. This file is the
only place the contract is written down; `infra_contract.py` is its implementation and
`tests/e2e/scenarios-infra/conformance.py` checks a provider against it over the wire.

## Targets

A target is a named entry in the profile, under the provider's config:

```toml
[config.k3s.targets.lab]
kind = "k3s"                 # must match the provider
tags = ["dev"]               # "dev", "prod", or your own; no "dev" tag means "treat as prod"
# ...provider settings: context, namespaces, bounds, credential, verify checks
```

No target, no call: every action takes `args.target`. The provider reads targets from the core with
the `config.get` api callback (key `targets`). A resource is `kind/name` inside a target
(`deployment/web`, `machine/148e...`).

## Verbs

Each verb is an `invoke` action of the same name, declared under `[actions]` in `plugin.toml` with
`writes = true` for the write verbs.

| Verb | Meaning | Writes | Grant needed at the provider's floor |
| --- | --- | --- | --- |
| `list` | resources in the target | no | never |
| `status` | one resource's state | no | never |
| `logs` | bounded log tail (at most 500 lines, 64 KiB) | no | never |
| `plan` | what a change would do, and a `plan_hash` | no | never: `plan` is always safe |
| `cost` | resource use and a spend estimate | no | never |
| `verify` | run the target's pre-registered post-conditions | no | never |
| `apply` | create or change; needs `plan_hash` | yes | `infra:<target>` unless the target is tagged `dev` |
| `exec` | run an argv (array, never a shell string) in a workload | yes | same |
| `scale` | change a count or size within the target's bounds | yes | same |
| `restart` | restart one workload | yes | same |
| `destroy` | delete one exact resource | yes | `infra:<target>:destroy:<kind>/<name>`, on every target |

A provider may add extras (`k3s`: `run`; `fly`: `reap_plan`, `reap`). An extra that changes anything
is declared `writes = true` and goes through the same gate.

## The write gate

Before a write verb touches the backend, the provider works out the grant it needs (table above)
and asks the core whether that grant is active: api callback `grants.check {name, reason}`.

- Active: the call runs and the receipt carries the grant's id.
- Not active: the core has opened a request for the operator; the provider answers
  `error.code = "grant_required"` with the grant's name and `rita grant approve <id>`.
- Nothing in `args` can stand in for a grant. A `grant_id` passed by the caller is ignored.
- With no core attached (the standalone form `python3 main.py <verb> '<json>'`), a gated write is
  refused.
- A target with no `dev` tag is gated like `prod`: missing tags are never headroom.

This is a floor. The core's policy can ask for more (the RFC's default asks for `apply` and `exec`
on every target); it can never make the provider accept less.

## Other rules every provider keeps

- `apply` takes the `plan_hash` that `plan` returned and refuses with `plan_changed` when the input
  no longer produces that hash. What was reviewed is what is applied.
- Bounds (`max_replicas`, `max_count`, `allowed_sizes`) come from the target; over the bound is
  `bound_exceeded`, decided before any backend call.
- `verify` runs only checks registered on the target. None registered is `errored`: "it is
  running" is not a post-condition.
- A missing backend tool (`kubectl`, `fly`) is `errored` with exit 127 and the install step. A
  missing metric or price is `errored`. Nothing unknown is reported as zero, skipped or passed.
- Credentials never appear in argv. They reach the backend tool through its environment
  (`KUBECONFIG` naming a 0600 file, `FLY_API_TOKEN`). The scope (`--context`, `-a <app>`) is explicit
  on every call.
- Output that returns to a session is bounded here and is not masked here: `data.masked = false`
  on `logs`. Masking is the core's job.

## Replies

A call that ran, whatever happened in the backend:

```json
{"id": "i7", "result": {"exit": 0, "state": "ran", "summary": "...", "data": {...}, "receipt": {...}}}
```

| `state` | Means |
| --- | --- |
| `ran` | did what was asked |
| `clean` | nothing to do (`plan` with no diff, `apply` with nothing to change) |
| `skipped` | deliberately not attempted; never used for a missing tool |
| `errored` | the backend failed; `exit` is non-zero and `summary` says why |

`receipt` is `{v, provider, target, verb, resource, args_sha256, exit, state, grant_id,
result_sha256, id}`; `id` is the sha256 of the rest. It is not signed here; the core signs audit
rows.

A call the provider refused before the backend:

```json
{"id": "i7", "error": {"code": "grant_required", "message": "... Fix: ..."}}
```

Codes: `bad_args`, `unknown_target`, `wrong_kind`, `bad_target`, `unknown_action`, `grant_required`,
`plan_changed`, `bound_exceeded`, `forbidden`, `unknown_resource`, `unsupported`.

## Writing a provider

1. Copy `infra_contract.py` and `shim.py` unchanged (a test checks the copies are identical).
2. Subclass `Provider`, one method per verb returning `result(...)` or `errored(...)`; raise
   `ContractError` to refuse. `main.py` is `shim.run(YourProvider())`.
3. Declare the eleven verbs in `plugin.toml`.
4. Add a fixture to `tests/e2e/scenarios-infra/harness.py` and a `test_<name>_conforms` case. The
   suite has four seeded bugs it must catch (`plugins/fake-infra/tests/test_conformance.py`).
