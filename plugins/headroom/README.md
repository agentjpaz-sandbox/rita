# headroom

A `router` plugin that answers one question: which model pool can take this work now?

**Behind another router** (the usual setup: `profiles/default` enables `scout`, then `headroom`,
both `enforce`) it does not route. The core runs routers as a chain in the profile's order and
hands each the decision of the one before it; headroom only constrains that decision by capacity
(`headroom/constrain.py`):

| Capacity of the upstream route | Answer |
| --- | --- |
| Its pool has room | The route is kept |
| Full or latched out, and an offered alternative has room | The first such alternative, in the upstream router's order |
| Nothing can be shown to have room (stale, missing or unconfigured readings) | The most conservative offered route (`conservative`, default `local`, `fast`, `balanced`, `deep`), `admitted` false, and `reason` names the missing reading |

A route that names no model (`not_models` prefixes, default `script:`) is kept untouched and is
never a destination. It never leaves the upstream route and its `alternatives`, so it cannot pick a route the first
router (and its policy) did not offer. `kind`, `owner`, `policy` and the upstream router's own
keys pass through; `upstream` (`route`, `layer`, `reason`) links the decision it adjusted, and the
core's audit row lists both answers under `routers`.

**Alone** (no decision on the request) it walks a task kind's ordered candidates (pool + model
alias) and takes the first one that may take work now.

Each router keeps its own switch. In `shadow` the core records headroom's answer (`shadow_route`)
and applies nothing.

## The rule: missing data is never headroom

Two separate inputs decide whether a candidate is taken. Neither stands in for the other.

| Input | Question | No data means |
| --- | --- | --- |
| Availability latch (`availability.py`) | Is this engine known to be out? | Not known to be out. Nothing more |
| Capacity reading (`pools.py`) | Is this pool known to have room? | No room |

So: no latch and no reading is a skip. Room and a live `limited` latch is a skip. A corrupt latch
record reads as "not latched" with a warning (it cannot park an engine) and still cannot route
anything, because the latch never grants room. A missing, malformed, non-finite, stale or
future-dated reading is an unreachable pool with `used_frac` 1.0.

## Pieces

| File | What it is |
| --- | --- |
| `headroom/constrain.py` | The capacity constraint on an upstream router's decision |
| `headroom/route.py` | Pure selection: overrides, cost order within a capability tier, degraded last, recorded skips, deny with the earliest recovery time |
| `headroom/admit.py` | One admit or deny per pool from its reading |
| `headroom/ladder.py` | The admission ladder (window at 100%, operator override, backstops, allowance, static slots) |
| `headroom/pools.py` | Adapters `window_usage`, `plan_usage`, `api_budget`, `self_hosted`, `engine_gauges` behind a `Reader` (`FileReader`, `FakeReader`) |
| `headroom/engine.py` | `free / busy / saturated / unknown` from serving gauges |
| `headroom/availability.py` | The registry: record, merge rule, clamp, short TTL, half-open canary, failure burst, signature detector. Store behind `get/put/delete/keys` (`MemoryStore` fake) |
| `headroom/service.py` | Everything wired together, no protocol; the decision log |
| `headroom/record.py` | `Decision` to `decision/v1` and to the log row |
| `main.py` | The wire side, through the SDK: the `prompt` handler and the actions |

## Events and actions

- Event `prompt`. When the request carries a `decision/v1` (a router ran before it), that
  decision is constrained and its `kind` is the task kind; otherwise headroom routes on its own
  for `default_kind`, else `default`. A router may not subscribe to tool
  events, so a per-spawn decision is the `decide` action.
- Actions: `decide`, `status`, `decisions`, `latch_set`, `latch_clear`, `note_success`,
  `note_failure`.

The plugin always decides, records its decision (the `decisions` action reads the log) and
returns its route; whether that route is applied is the core's switch and nothing else. When no
candidate can take the task it returns no route and a `context` line naming the earliest recovery
time. A canary is a real dispatch, so one is claimed only for kinds listed in `canary_kinds`:
leave that empty unless the switch is `enforce`.

`decision/v1`: `route` is the model alias, `layer` is `headroom`, `alternatives` are the skipped
aliases in order. Extension keys: `pool`, `pinned`, `admitted`, `skipped`, `canary`, `warnings`.
No `confidence` (admission is deterministic).

## Config (`[config.headroom]` in the profile, read through `config.get`)

```toml
default_kind = "build"
canary_kinds = []                      # kinds trivial enough to be a limited engine's canary

[task_kinds]
build = [{ pool = "plan-a", model = "balanced" }, { pool = "local-c", model = "local" }]

[last_resort]
build = "deny"                         # or a candidate; a last resort is labelled, never "admitted"

[pools.plan-a]
kind = "plan"                          # subscription | plan | api_budget | self_hosted
engine = "vendor-x"                    # availability engine id; defaults to the pool name
cost_per_task = { build = 0.01 }

[pool_sources.plan-a]
adapter = "plan_usage"
path = "/path/a/probe/writes.json"
slots = 2
max_age_s = 1800

[[signatures.vendor-x]]                # what a limit failure looks like at this engine
pattern = 'usage limit reached.*?(?P<reset>\d+) seconds'
cause = "usage_limit"
reset = "seconds"                      # seconds | epoch | iso
```

A pin bypasses admission, so only `operator` and `profile` sources may pin; a pin in a request is
demoted to a prefer and the demotion is recorded.

## Test

```sh
target/release/rita test headroom        # unit tests and scenarios/
tests/e2e/run.py 19-router-chain        # the real daemon: second in a chain of two active routers
```

Standard library only; no network, no credentials. The seeded-red tests are in
`tests/test_constrain.py` (`Red`) and
`tests/test_service.py` (`Invariants`): each breaks one reader on purpose and shows the "zero
attempts at a limited engine" and "no reading, no route" invariants fail.

## Stubbed or not ported

- No probes. Snapshot documents are written by the deployment; nothing here calls a provider or
  a metrics server. `plan_usage` uses the neutral keys `stale` and `error`.
- The capacity controller and its allowance record: the ladder runs on static slots and its
  reason says so. An allowance document is honoured if `allowance_path` names one.
- The cache-aware cost model: `costs` is a plain `{"pool/model": number}` table in config.
- The outcome join and demotion proposals of the source's offline evaluator.
- Operator-source overrides exist in `route.py`; `main.py` only maps profile config (`override`)
  and request arguments.
- Registry writes are read-merge-write through the core store with no lock, and the decision
  log (`decision/<ms>-<id>` keys) is not rotated.
- Detector fixtures are synthetic; a deployment adds its recorded failures beside its
  signature table.
