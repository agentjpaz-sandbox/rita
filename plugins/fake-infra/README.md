# fake-infra

A deterministic `infra` provider over a JSON state file. It manages nothing real. It exists so
that policy, grants and the `rita deploy` path can be tested with no cluster, and it is the
reference implementation of the provider contract: **[CONTRACT.md](CONTRACT.md)**.

## Actions

The eleven contract verbs: `list`, `status`, `logs`, `plan`, `apply`, `exec`, `scale`, `restart`,
`destroy`, `cost`, `verify`. No events.

```toml
[plugins]
enable = ["fake-infra"]
[switches]
fake-infra = "enforce"
[config.fake-infra.targets.sandbox]
kind = "fake"
tags = ["dev"]
state_file = "/tmp/fake-infra-state.json"
max_replicas = 1
```

```sh
rita plugin invoke fake-infra plan --args '{"target": "sandbox", "desired": {"deployment/web": {"replicas": 1}}}'
```

`plan` computes a real diff between `desired` and the state file; `apply` makes it true. `logs`
returns lines that contain a planted secret (`sk-fake-PLANTED-...`) so that a masking test has
something to catch. `cost` returns fixed numbers.

Fault knobs, in the state file under `faults`: `fail_next: {"<verb>": <exit>}` (one call),
`hang_ms`, `partial_apply`.

## Test

```sh
target/release/rita test fake-infra                 # unit tests, the conformance suite, scenarios
tests/e2e/scenarios-infra/run.sh                    # every infra and deploy test, no rita binary needed
```

`tests/test_conformance.py` runs the shared suite against all four providers (`fake-infra`, `compose`, `k3s`, `fly`) and against four
seeded bugs (`RITA_FAKE_INFRA_SEEDED_BUG`: `no-write-gate`, `plan-mutates`, `ignore-plan-hash`,
`trusts-args`); each must turn the suite red.

## Files

`infra_contract.py` (the contract; source of the copies in `compose`, `k3s` and `fly`), `shim.py` (the only
file that knows the wire protocol), `provider.py`, `main.py`.
