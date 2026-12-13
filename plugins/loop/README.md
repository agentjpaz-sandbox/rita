# loop

The dev loop as a state machine in code. A run moves through stages; each `step` runs exactly one
stage and appends exactly one row to a ledger. What comes next is decided by a pure function from
evidence the plugin measured itself. What a worker says about its own work is recorded and
compared with that evidence, and decides nothing.

## Stages

| Loop | Stages |
| --- | --- |
| `dev-loop` | UNDERSTAND → SPEC → TEST-FIRST → IMPLEMENT → SELF-VERIFY → REVIEW → SHIP → DONE |
| `investigate` | INVESTIGATE → DONE (read-only: any change to the workspace ends the run) |

| Stage | Who works | Evidence the plugin collects | Passes when |
| --- | --- | --- | --- |
| INVESTIGATE | model (`alias:plan`) | workspace tree and head before and after; `answer.md` | tree and head unchanged and an answer exists |
| UNDERSTAND | model (`alias:plan`) | `scope.md` in the run's artifacts directory | it exists and is not empty (`trivial` in the run config skips SPEC) |
| SPEC | model (`alias:plan`) | `spec.md` | all six headers are present |
| TEST-FIRST | model (`alias:test`) | exit code of the verify command | the check ran and **failed** (red) |
| IMPLEMENT | model (`alias:write`) | workspace tree id | it differs from the tree after the previous fire |
| SELF-VERIFY | nobody | exit code of the verify command | exit 0 |
| REVIEW | the `review` plugin (`alias:review-1`, then `review-2`) | a signed receipt, verified against the operator's keys | a clean receipt for exactly this tree and diff |
| SHIP | nobody | commit, then the forge's answer | a draft pull request exists for the commit |

Back-edges and budgets (defaults; `budgets` in the run config):

- SELF-VERIFY fails → IMPLEMENT; the third failure escalates.
- REVIEW blocks → IMPLEMENT; the second block escalates.
- Three consecutive fires without a pass escalate, whatever the stage. This is the exit every
  blocking state has.
- A run gets 12 fires. The thirteenth is not run: the run escalates without briefing a worker.
- SHIP failure escalates. There is no retry around the forge and no way to merge or mark ready.

A check has four states and only one advances: `clean` (ran, exit 0), `failed` (ran, non-zero),
`skipped` (configured off), `errored` (no command, setup failure → exit 2, timeout → exit 124).
A worker that claims success the evidence does not support is recorded as `claim_unverified`.

## Layout

| File | What |
| --- | --- |
| `rust/src/machine.rs` | `step(state, evidence, claimed, budgets) -> Transition`. Pure. |
| `rust/src/runner.rs` | `Runner` trait; `WorktreeRunner`, `ContainerRunner`, `FakeRunner` |
| `rust/src/ledger.rs` | `Row`, the `Storage` trait, `MemoryStore`, `JsonFileStore` |
| `rust/src/claim.rs` | the claim rule (one run per subject, lease with expiry) |
| `rust/src/engine.rs` | `start`, `fire`, `status`, `stop` |
| `rust/src/adapters.rs` | `Worker`, `Reviewer`, `Shipper`, `Probe` (git), `Clock`; command-backed implementations |
| `rust/src/review.rs` | `PluginReviewer` (the review plugin through the daemon), `Checked` (a command adapter held to a signed receipt), receipt verification |
| `rust/src/wire.rs` | the five actions over the SDK; splits caller args from operator config |
| `prompts/*.md` | one brief per model stage |

## Actions

Served through the SDK (`rita_sdk::run_stdio`); invoke one with
`rita plugin invoke loop <action> --args '{...}'`. Replies are `{"id","result"}` or
`{"id","error":{"code","message"}}`.

| Action | Args | Result |
| --- | --- | --- |
| `start` | `kind` (`dev-loop`\|`investigate`), `subject`, `task`, `repo`, optional `base`, `trivial` | `{row}`; a duplicate start returns the open run |
| `step` | `run`, optional `owner` | `{row}`: the stage row just written |
| `status` | `run` | `{row, state}` |
| `stop` | `run` | `{row}` |
| `render` | `run` | `{text}` |

A caller names the work and nothing else. `start` refuses any other key. Everything that decides
what is executed and how it is judged is the operator's, in the profile:

```toml
[plugins]
enable = ["loop"]
[switches]
loop = "enforce"
[config.loop]
worker_command = ["my-model-adapter"]     # argv lists, never shell strings
review_plugin = "review"                  # REVIEW runs the review plugin through the daemon
review_trusted_keys = ["<base64 public key>"]   # required with review_plugin; or a table key id -> key
# review_tier = "full"                    # the tier asked for, and required of the receipt
# review_command = ["my-review-adapter"]  # instead of review_plugin; with review_trusted_keys set its
#                                         # answers must carry a `receipt` that verifies
forge_command = ["my-forge-adapter"]
verify_command = ["make", "ci"]           # empty: detect `make ci`; nothing detected is `errored`
# verify_skip_reason = "..."              # recorded as `skipped`, which never advances
# runner = "worktree" | "container"; image, container_runtime; budgets, limits, claim_ttl_secs
[config.loop.aliases]
plan = "balanced"
test = "fast"
write = "balanced"
review-1 = "deep"
review-2 = "deep"
```

State (the ledger, claims, workspaces, artifacts) is under the core's per-plugin state directory.
Each model stage's token counts go to the core's meter (`purpose = "loop.<stage>"`).

`bad_config` also covers `review_plugin` without `review_trusted_keys`, and `review_plugin` with
`review_command`.

Error codes: `unknown_run`, `terminal`, `already_running`, `unbound_alias`, `bad_config`, `setup`,
`store`, `bad_args`, `unknown_action`.

Each `*_command` gets its request as one JSON line on stdin (`StageBrief`, `ReviewRequest`,
`ShipRequest` in `adapters.rs`) and answers with JSON on the last line of its output.

## Test

```sh
target/release/rita test loop          # cargo tests, release build, scenarios/*.json
tests/e2e/run.py loop-stages           # through the real binary and daemon
tests/e2e/run.py loop-review-plugin     # REVIEW through the real review plugin and daemon
```

54 Rust tests: the transition table, the storage contract for both stores, the runner over real
processes, the Investigate and Code scenarios over a real temporary git repository with a fake
model, fake reviewer and fake forge, their seeded failures, the actions through the SDK, and REVIEW
through the review plugin's own code and fake engine with its receipt verified (clean, blocking,
tampered, untrusted key, fake engine refused, the daemon unreachable).
Three plugin scenarios. The e2e scenario `13-loop-stages` drives both loops one `loop.step` at a
time with a fake model whose first implementation is wrong: the machine's own run of the check
fails, the run goes back, and a killed daemon loses nothing. Needs `git`, `sh` and `python3`; no
network.

## Stubbed or not done

- **Core store**: the ledger is `JsonFileStore` (JSON lines and a lock file) under the plugin's
  state directory, not rows in the core's SQLite store. The `Storage` trait is the seam.
- **Review**: with `review_plugin = "review"` the REVIEW stage sends `review.run` to the daemon
  (the request `rita plugin invoke` sends, so it is decided and audited like any invoke; the core
  signs) with the diff from the run's base to the tree, then verifies the receipt with the gate's
  code (`rita_gate::receipt`): a key from `review_trusted_keys` (never the receipt's own), the
  digest and Ed25519 signature, no fake engine unless the test-only `review_allow_fake_engine`, the
  tree as `subject.head_sha`, the diff's sha256, the tier asked for. Any refusal is `errored`, with
  the reason on the row. Tested with the review plugin's fake engine only (`tests/review_plugin.rs`
  through a stand-in for the daemon, e2e `85-loop-review-plugin` through the real one). A plugin
  reaches another only through the daemon: with none running, REVIEW is `errored` and says to
  start it. With neither `review_plugin` nor `review_command` the REVIEW stage is `incomplete`.
- **Worker, forge**: reached through adapter commands. No real model adapter or forge plugin is
  called by any test; SHIP does not use the forge plugin.
- **Container runner**: the argv and the missing-runtime path are tested; no real container run
  is. The credential-excluding snapshot of the source is not ported: the container mounts the
  loop's own worktree. The scratch-pod runner is not ported.
- **Tracker projection**: `render` produces the legacy text; nothing publishes it.
- **Multi-repo verify, ordered ship, post-deploy, the controller's phases**: not ported.
- Rust 1.89 or later (`File::lock`).
