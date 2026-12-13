# gate

The merge gate. It answers one question about a pull request, "may this merge now?", from three
kinds of evidence: signed review receipts, the forge's CI statuses, and the pull request itself.
Its public answer is a commit status on the head commit. The rules are code
(`rust/src/decide.rs`), applied in a fixed order with fixed exit codes (`rust/src/gate.rs`).

Crate: `plugins/gate/rust` (`rita-gate`). It links `plugins/forge/rust` and talks to the forge
only through the `Forge` trait. Tests use the fake forge.

## Actions

| Action | Does | Writes |
| --- | --- | --- |
| `check` | Decide. | nothing |
| `evaluate` (also `status`) | Decide, and publish the review verdict as a commit status on the head commit. | one status |
| `merge` | The whole gate: lock, review evidence, status, CI (polled), head re-check, merge pinned to the reviewed head, landing check. With `no_merge: true` it stops after a clean review and leaves the pull request open. Needs the grant `gate:merge`. | status, merge, closes an empty pull request |
| `verify_receipt` | Verify one receipt against the trust store and, when `head_sha` is given, that head (and `diff_sha256` or `diff_hex`). | nothing |

Arguments of the first three: `repo` (`owner/name`), `pr` (number) or `head` (branch; the gate
never creates a branch or a pull request), optional `receipts` (array), `actor`, `session`.

Result: `{decision: "allow"|"deny", exit, step, reasons[], evidence{pr, head, diff_sha256,
receipt, verdict, ci, rejected_receipts[], status_published, merged, merge_sha}, steps[],
shadow}`. A deny is a result, not an error. `exit` is the gate exit code.

No events. The plugin is on demand.

## Step order and exit codes

| Step | Does | Fails with |
| --- | --- | --- |
| arguments | repository and pull request (or head branch) are well formed | 5 |
| resolve-pr | the pull request exists and is open (already merged: allow, nothing done; a draft cannot be merged) | 3 |
| empty-diff | a pull request that changes no file; `merge` closes it | 7 |
| lock | one run per pull request (`merge` only): `flock` on a file per repository and number | 11 |
| review | read diff, comments, receipts; reuse or re-review; publish the verdict | 6, 8, 10, 12 |
| no-merge | reviewed clean and asked to stop | 0 |
| ci | required contexts, or the advisory rule; `merge` polls every `ci_poll_s` up to `ci_timeout_s` | 1, 2, 3 |
| head-stability | the head is still the reviewed commit | 9 |
| final-review-evidence | receipts and comments are read again: blocking wins, and some verdict must name this head | 6, 8, 10 |
| merge-payload | title `<title> (#n)`; body plus `Reviewed-SHA: <sha>` and `Merged-By: <actor> session=<id>` | |
| merge-api | merge with the expected head pinned | 4, 9 |
| merge-verification | the pull request is merged at source | 4 |

Every non-zero exit means nothing was merged.

| Exit | Meaning |
| --- | --- |
| `0` | Allowed: merged; or checked and mergeable; or reviewed clean and left open; or already merged |
| `1` | CI failed |
| `2` | CI did not finish before the deadline (for `check` and `evaluate`: has not finished) |
| `3` | No usable pull request (missing, closed, a draft on `merge`), or its CI evidence could not be read |
| `4` | The merge was refused or did not land |
| `5` | Bad arguments |
| `6` | A blocking review verdict stands for the head |
| `7` | The pull request changes nothing |
| `8` | No valid review verdict for the head and diff, or the review evidence could not be read. Fail closed |
| `9` | The head moved while the gate ran |
| `10` | The review status could not be published |
| `11` | Another run holds the pull request's lock, or locking is unavailable |
| `12` | No review slot in time (reported by the reviewer); nothing ran |

A test fails if this table and the code's exit codes drift apart.

## Rules

- **Review evidence** (`review_state`). Only authentic receipts for this repository and pull
  request count. For the head and diff in front of the gate, a blocking verdict wins over any
  number of clean ones, whatever the order, unless cleared. Some verdict must name this head and
  this diff; otherwise exit 8. A receipt for another head is not evidence for this one.
- **Clearing** (`clears_blocking`). A blocking verdict stops blocking only when, for every
  finding it holds (`confirmed` or `unverified`): a rebuttal comment (`Review finding refuted:
  <file> -- <evidence>`) naming the finding's file was posted after the verdict; a later receipt
  for the same head that follows the verdict through `parent`, issued after the rebuttal,
  records that finding's hash as `refuted`; and no such receipt records it as `confirmed` or
  `unverified`. Absence from a later review never clears. See "Deviations" below.
- **Reuse** (`reuse_decision`), used when a reviewer is wired in. The newest verdict is reused
  only when it names the current head and diff, cites no file outside the pull request's file
  list, and no rebuttal was posted after it. Anything else means review again. A reused blocking
  verdict still blocks, and its status is republished on the head.
- **Reviewer result** (`review_action`): exit 0 proceed; 10 block; 3 retry while attempts
  remain; 4 (truncated) never retried; 12 deferred; anything else cannot complete. Exit 0 or 10
  must come with a receipt that verifies for this pull request; the receipt decides, not the
  exit code.
- **CI** (`ci_state`). Newest status per context. With required contexts, only those count and
  one that has not posted is pending. Without, every context counts except the gate's own and
  those ending in `(advisory)`. `success` and `skipped` pass. No status at all is pending, unless
  the repository has no CI: no workflow files, no status from anyone else, nothing required.
- **Status** (`status.rs`). Clean is `success`, blocking is `failure`, on the head commit, under
  `status_context` (default `rita/review`). There is no status for a review that did not run:
  absence is the signal. A status is never placed on a commit the receipt does not name. If the
  status cannot be published the gate stops with 10, whatever the verdict.
- **Head**. The merge names the reviewed commit; the forge refuses anything else. The head is
  re-read after CI and the pull request is re-read after the merge call.

## `receipt/v1`

The format is the review plugin's (`plugins/review/README.md`); `schema/receipt.v1.schema.json`
here is a copy of its schema. `rust/src/receipt.rs` verifies it in that document's order:

1. Top-level fields are exactly `body`, `digest`, `signature`.
2. `digest` is the sha256 of the canonical JSON of `body`.
3. `signature.alg` is `ed25519`; `signature.key_id` equals `body.key_id`.
4. The public key is looked up by `body.key_id` in the gate's own trust store.
   `signature.public_key` is never read.
5. The key id is `ed25519:` plus the first 16 hex digits of sha256(raw key).
6. The Ed25519 signature (64 raw bytes, base64) is checked over the canonical body only.
7. `schema`, `kind`; the verdict agrees with `counts.blocking`; `subject.repo`, `subject.pr`,
   `subject.head_sha` and `diff_sha256` are the pull request, head and diff being gated. A
   receipt with no `subject.pr` cannot be tied to a pull request and is not used.
8. `reviewer.engine == "fake"` is refused unless `allow_fake_engine` is set (tests only).

The review plugin's two vectors (`rust/tests/fixtures/receipt-vector-{clean,blocking}.json`)
both verify (with `allow_fake_engine`, since they were made by the fake model); their tampered
and stale-head variants are rejected; the canonical body matches `canonical_body` byte for byte.

Fields the task asked for, by name in this format: subject commit `body.subject.head_sha`; diff
hash `body.diff_sha256`; lens set `body.lenses`; verdict `body.verdict`; findings summary
`body.findings`; signer key id `body.key_id`; timestamp `body.issued_at`; signature
`signature.value`.

## Config

This plugin's section of the profile. The forge keys are the forge plugin's, repeated here
because the gate links the forge crate.

| Key | Meaning |
| --- | --- |
| `kind`, `base_url`, `token_secret`, `timeout_s`, `fake_state`, `fake_seed` | The forge (see `plugins/forge/README.md`) |
| `status_context` | Default `rita/review` |
| `trusted_keys` | A list of public keys (base64 of 32 raw bytes), or a table of key id (`ed25519:<16 hex>`) to public key |
| `receipts_dir` | A directory of receipt JSON files, read at each look. An unreadable file is an error; a receipt naming another repository or pull request is skipped. Point the review plugin's own `receipts_dir` here and every receipt it signs is seen |
| `reviewer` | The review plugin's name (`"review"`). When no recorded verdict can be reused, `evaluate`, `status` and `merge` send it `review.run` through the daemon with the forge's diff, the head, the pull request and `min_review_tier`; its receipt is judged like any other. `check` never starts a review. Unset: the gate only consumes receipts |
| `review_timeout_s` | 3600 |
| `rita_command` | Tests only: a command standing in for the daemon (`plugin invoke ...`) |
| `lock_dir` | Default `<state path>/gate-locks`. With none, `merge` is refused |
| `mode` | `enforce` (default) or `shadow`: decide and report, change nothing on the forge |
| `ci_timeout_s`, `ci_poll_s` | 900 and 10 |
| `allow_fake_engine` | Test-only. Accept receipts from the review plugin's fake model |
| `min_review_tier` | `full` (default) or `quick`. Order: quick < full. A clean verdict from a lower tier is refused with the reason; a blocking verdict of any tier still blocks |
| `extra_review_tiers` | Tiers outside that order whose clean verdict counts. Empty by default, so `hotfix` counts only when the profile lists it: `["hotfix"]` |

Wire shim: `rust/src/shim.rs` is the only file that touches the wire protocol.

## Test

```
CARGO_TARGET_DIR=$PWD/target cargo test -j2 -p rita-gate
```

No network, no credentials. Every rule is seen passing and failing.

`rita test gate` also runs `scenarios/*.json` through the core: `evaluate` on a clean, a blocking,
a stale-head, a tampered and a fake-engine receipt. The receipts, the fake-forge seed and the
expected outcomes under `scenarios/` are written by `cargo run -p rita-gate --example fixtures`,
signed with a fixed test seed (not a secret; trusted only by these scenarios).

e2e, through the real `rita` binary and daemon: `tests/e2e/run.py gate-evaluate`
(`tests/e2e/scenarios/40-gate-evaluate`). `rita plugin invoke gate evaluate` answers `ok: true`
with the gate's decision in `result`; a gate denial is `result.decision = "deny"` and a non-zero
`result.exit`, not a failed invoke.

## Deviations from the source gate

- **Clearing has weaker evidence than the source.** The source receipt recorded when a review
  began and which rebuttal comments it read. `receipt/v1` records neither. The rule here asks
  for a rebuttal comment older than the refuting receipt and a `parent` link instead. It cannot
  prove the review read the rebuttal. If that matters, add `started_at` and `rebuttals` to the
  format and tighten `clears_blocking`.
- Ordering uses `issued_at` (signed, whole seconds) and forge comment times. A core audit
  sequence number would be better.
- The gate runs the review only when `reviewer` is set (the review plugin, reached through the
  daemon: the core has no api verb for one plugin to call another, so `rust/src/invoke.rs` sends
  the request `rita plugin invoke` sends to the daemon's socket). With no daemon, the review
  cannot run and the answer is exit 8 with the reason. Unset, with no verdict for the head the
  answer is exit 8 and "run the review". Tested with the review plugin's fake engine only.
- Reuse across "the head differs only by base-only merges" is not implemented: a new head needs
  a new review.

## Not done

- Release flow (base branch policy, release-base recheck).
- Stacked pull requests.
- Provenance of moved copies.
- Ticket intake.
- Selective CI (which jobs must re-run after a fix) and rerunning failed jobs.
- The draft-time guard (`pre_tool`: hold `pr ready` and non-draft create without a clean receipt).
- Operator override. In rita it must be an audited operator grant; nothing here reads an
  environment variable or accepts an override argument.
- Merge-budget recheck on the merged tree; auto-push and branch creation; pull request creation
  and body backfill; gate self-re-exec from the default branch (the installed plugin is the gate;
  nothing is read from the workspace under review); reviewer snapshot; worktree cleanup.
- A CLI with process exit codes. The exit code is the `exit` field of the result.
- Receipts are read from the call's arguments, `receipts_dir` and the wired reviewer, not from the
  core's store (a plugin's store is its own namespace; the core offers no shared one).

## Organisation-specific

Nothing here names a host, owner, key or context of an organisation. These belong in the
organisation's own directory (`orgs/<org>/`): the status context its branch
protection already requires (`review/decorrelated` there), the forge address and token secret,
the trusted review keys, a renderer for its legacy verdict comment format if old and new gates
must coexist, and its tracker bindings.
