# review

Layered code review as a rita plugin. It reviews one diff with a set of isolated lenses, checks
every finding with a verifier, decides what may block with deterministic rules, and signs the
verdict as a `receipt/v1`. Python 3.13, standard library only.

A review has four outcomes: **clean**, **blocking**, **nothing to review**, and **did not
finish**. Only the first two produce a receipt. An incomplete review is never reported as clean;
it signs nothing, and the absence of a receipt is the signal.

## Test

```
target/release/rita test review          # unit tests, then scenarios/*.json through the real plugin host
tests/e2e/run.py 11-review-receipt       # the real binary and daemon: verdicts, receipts, audit, meter
cd plugins/review && python3 -m unittest discover -s tests -t .   # unit tests alone
```

No network, no credentials, no model. The OpenSSL cross-checks are skipped when `openssl` is not
installed; everything else runs either way.

## Actions

Declared under `[actions]` in `plugin.toml`: `run` and `verify_receipt`, which the audit log
records as `review.run` and `review.verify_receipt`. The plugin subscribes to no events.

```
rita plugin invoke review run --args '{"diff_path": "/abs/change.patch", "head_sha": "<sha>"}'
rita plugin invoke review verify_receipt --args '{"receipt_path": "/abs/receipt.json", "expect_head_sha": "<sha>"}'
```

What the plugin takes from the core:

- **Config**: `[config.review]` in the profile.
- **The signing key**: the secret `review-signing-key` (an unencrypted PKCS#8 Ed25519 PEM; make
  one with `python3 -m rita_review keygen <path>`), declared under `[capabilities] secrets`. The
  key stays in the core: the plugin asks for its public key (`secrets.public_key`) and for each
  signature (`secrets.sign`, audited by name as `secret_signed`); it never sees the key bytes. Mark
  it sign-only in the profile (`[dials] sign_only_secrets = ["review-signing-key"]`) so that no
  plugin can reveal it. Put it in the secrets directory of the rita config directory or in
  `RITA_SECRET_REVIEW_SIGNING_KEY`. If `signing_key_path` is set in the config (by hand, outside
  the core), that file is used instead.
- **Metering**: one `meter.record` per model call, with purpose `review:<role>:<agent>` and, as
  the model, the alias the profile's `models` table binds to the request's kind.

Under the core the caller may be the agent whose change is under review, so it names the subject
only. `signing_key_path`, `signer`, `model`, `registry_path`, `levers`, `profile`, `anchor` and
`style_blocking` are refused as arguments and come from the config; `fake_script` is accepted only
when the config says `model = "fake"`. `tier` and `lenses` can be chosen by the caller and are
recorded in the receipt, so a gate must require the tier it wants.

### `run`

| Argument | Meaning |
| --- | --- |
| `diff` or `diff_path` | The unified diff to review. Or `checkout` with `base_sha` and `head_sha`, and the plugin runs `git diff base...head` |
| `head_sha` | Required. The commit the verdict is for. A commit id, never a branch name |
| `base_sha`, `repo`, `pr` | Recorded in the receipt's subject |
| `tier` | `quick` (default), `full` or `hotfix` |
| `lenses` | An explicit lens set instead of the tier's. Every id must be registered |
| `fake_script` | Canned answers for the fake model; only with `model = "fake"` in the config |
| `author_session` | The session that wrote the change. The caller must pass it: the SDK does not hand an action its invoking session |
| `reviewer_session` | A session offered as reviewer context. Refused when it is the author's |
| `run_timeout_s`, `parent`, `out_dir` | Run cap; digest of the previous receipt; where to write `summary.json` and `receipt.json` |

Result: `exit_code`, `exit_meaning`, `complete`, `verdict` (`clean`, `blocking` or null),
`receipt` (or null), `summary`, `error`, `signer_backend`, `signing_key_source` (`core` or
`file`), `metered_calls`.

Config (`[config.review]` in the profile, fetched with `config.get`): `signing_key_path`,
`signer`, `model`, `program`, `models` (model kind to alias), `tier`, `levers`, `profile`,
`style_blocking`, `anchor`, `registry_path`, `trusted_keys` (key id to base64 public key),
`receipts_dir` (every signed receipt is also written there as `<digest>.json`, where the gate's
`receipts_dir` reads it; config only, refused as an argument; the result names the file as
`receipt_filed`).

### `verify_receipt`

Arguments: `receipt` or `receipt_path`; `public_keys` (key id to base64 public key) or
`public_key`; optional `expect_head_sha`, `expect_diff_sha256` or `diff`/`diff_path`;
`trust_embedded_key` (integrity only). Result: `valid`, `problems`, `trusted`, `verdict` (null
when invalid), `head_sha`, `diff_sha256`, `key_id`, `digest`, `exit_code`.

### Command line

```
python3 -m rita_review keygen review-key.pem
python3 -m rita_review run --diff change.patch --head <sha> --key review-key.pem --out out/
python3 -m rita_review verify-receipt out/receipt.json --public-key <base64> --head <sha> --diff change.patch
python3 -m rita_review lenses
```

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Complete, verdict clean, receipt written. For `verify-receipt`: the receipt is valid |
| `2` | Nothing to review: the diff is empty. No receipt |
| `3` | Incomplete: a lens, the synthesizer, a verifier batch or the signer did not finish. No verdict, no receipt |
| `4` | The per-stage timeouts add up to more than `run_timeout_s`. Nothing ran |
| `5` | Bad request: bad arguments or config, unknown lens, no signing key, reviewer offered the author's session |
| `6` | Reserved: no review slot (admission is not ported) |
| `7` | Reserved: incremental batch pending (incremental mode is not ported) |
| `10` | Complete, verdict blocking, receipt written |
| `11` | `verify-receipt`: the receipt must not be relied on |

Only `0` is a pass. The numbers are the source pipeline's (2, 3, 4, 6, 7) and its gate
adapter's (0, 10, 5).

## Pipeline

| Layer | Module | What it does |
| --- | --- | --- |
| 0 deterministic | not ported | Recorded in `summary.stages` as `skipped`. A caller with a digest or static report passes it in and the lenses receive it as a file |
| 1 lenses | `lens.py` | One fresh model request per lens sample |
| 2 synthesis | `stages.py` | One synthesizer run; its follow-ups run as round 2 lens runs |
| 3 verify | `stages.py` | One verifier run per batch of 3 findings |
| 3 classify | `classify.py`, `precision.py` | Deterministic; no model call |
| receipt | `receipt.py`, `signer.py`, `canonical.py` | Signs the verdict |

The order is lenses, then synthesis, then verification: follow-up findings from round 2 have to
be verified like any other, so the verifier runs last.

`summary` keys: `base`, `head`, `diff_sha256`, `tier`, `lenses`, `engine`, `complete`,
`incomplete_reasons`, `stages`, `findings`, `invalid_findings`, `blocking`, `advisory`,
`followup_tickets`, `merges`, `rejected`, `disputed` (always empty), `unverified`, `duplicates`,
`unanswered_followups`, `rejected_followups`, `residual_risk`, `precision_metrics`, `verdict`.

### Isolation

- Each request gets a new session id. A session id equal to the author's, or used twice in a run,
  is refused (`IsolationError`, exit 5).
- A request is handed a prompt file, a task text and a directory of input files (`diff.patch`,
  `changed-files.txt`, and `digest.md`/`static.md` when supplied). Nothing else.
- The child command (`model.child_argv`) for an isolated lens: user settings only, no MCP servers
  (`--strict-mcp-config`), the lens prompt replaces the system prompt, tools `Read,Grep,Glob` plus
  `Bash` limited to the registered prefixes, `Edit`, `Write`, `NotebookEdit` and `mcp__*`
  disallowed. The task goes on stdin.
- The synthesizer and verifier stages take `max_turns` too (default 4; the verifier ships with 12).
- A lens that hits `max_turns` is resumed once with no tools and asked for its answer so far; the
  result is labelled `partial`. A second empty answer is `INCOMPLETE(<lens>, max_turns)`.
- An empty-handed lens is retried once in a new session. A timeout or engine error is not retried.
- Cost floor: a reply whose engine reported no usage, or fewer input tokens than
  `baseline + diff_bytes/4 * 0.5`, is an engine error, never a verdict.
- The diff, follow-up leads and finding bundles are hostile data. Task texts and the verifier and
  synthesizer prompts say so.

### The model interface

`model.Model` has one method, `run(ModelRequest) -> ModelReply`.

- `FakeModel` is deterministic. With a script it returns canned answers per agent. Without one,
  lenses match three fixed patterns on added lines, the verifier confirms a finding exactly when
  its quote is the added line it cites, and the synthesizer stops. It is a fixture, not a reviewer.
  A receipt it produced carries `reviewer.engine = "fake"`; a gate must refuse that outside tests.
- `ChildProcessModel` starts one agent CLI child per request. See "What is stubbed".

## Lens registry

`lenses.toml` is the only source of lens ids; an unlisted lens is refused. Fields: `kind` (a
model kind, `judgment` or `general`, bound to an alias by the profile), `mode` (`isolated` or
`session`), `rounds`, `followup_targets`, `timeout_s` (required per lens), `samples`,
`max_turns` (default 4), `stall_s` (300), `bash` (allowed command prefixes; `git log`, `git show`
and `git diff` are refused because each can write a file with `--output`), `bash_if`, `prompt`.
Stages: `synthesizer`, `verifier` (`batch = 3`, `timeout_s = 600`, `timeout_per_finding_s = 700`).
Tiers: `quick` (3 lenses, no synthesis round), `full` (all lenses), `hotfix` (2 lenses).

Twelve lenses ship, with prompts rewritten to be organisation-neutral (`lenses/<id>.md`):
structural, adversarial, access, reliability, effect-test, producer-consumer-effect,
gating-discipline, concurrency-ordering, deploy-verification, resource, prompt,
architecture-refactoring.

### Source lenses that are organisation-specific

These are not shipped. They belong in the organisation's own module (`orgs/<org>/`), registered
through `registry_path`.

| Source lens | Why it is organisation-specific |
| --- | --- |
| `integration-reviewer` | `mode: session`: it needs the organisation's platform map, per-repo docs and sibling repo clones, loaded from the operator's own settings and MCP servers |
| `code-reviewer` | `mode: session`: reads the organisation's conventions; its prompt names that organisation's secret store and deployment tool |
| `intent-reviewer` | `mode: session`: checks the diff against the organisation's rules files and its issue tracker's tickets |
| `security-auditor` | The prompt prescribes that organisation's secret store, model gateway and companion tooling |
| `ticket-inventory-`, `ticket-supersession-`, `ticket-direction-`, `ticket-owner-`, `ticket-risk-reviewer` | Ticket intake lenses (`subject: ticket`), tied to that organisation's tracker. Not diff lenses |

Also organisation-specific and left out: the repo tier globs (this plugin takes `style_blocking`
and `anchor` as settings), model aliases per lens, the status context name and the verdict
comment format.

## Findings and blocking rules

Finding format: `schema/review-finding.v1.schema.json`. The runner assigns `id` (`<lens>-<n>`)
and `lens`; a model-supplied value for either is overwritten. A malformed finding is kept under
`invalid_findings` and makes the run incomplete.

Classification (`classify.py`), in order:

1. A verifier verdict counts only for an id in its own batch, answered exactly once.
2. No verdict: `unverified`, which stays a blocking candidate.
3. `real` with a proof under 12 characters is downgraded to `plausible`.
4. The verifier's `severity`, when valid, replaces the lens's.
5. A non-refuted critical or important finding with no named harm (under 12 characters) becomes a
   suggestion, with `severity_reason` recorded.
6. `false-positive` at any severity: `rejected`. Refutation wins over a duplicate annotation.
7. `duplicate_of` naming another id of the run: `duplicates`.

Precision (`precision.py`), default levers `anchor-line, anchor-quote, dedupe, style-linter`: a
blocking finding must sit on an added line and quote an added line of that file (12+ characters,
whitespace folded); near-duplicates (same file and lines within 3, or a near-identical claim)
collapse to the most severe, crediting every lens. A demoted finding goes to `advisory` with
`demoted_by`. Nothing is dropped. Other levers: `severity`, `consensus`, `strict`. `anchor =
"verified"` lets a finding outside the diff block when it quotes the file at head and the file is
relevant.

Blocking profile (`[blocking] profile`): `severity` (default) blocks on critical and important
only; `any-unrefuted` blocks on every finding the verifier did not refute.

Differences from the source rules, each deliberate:

- `anchor-quote` also accepts the finding's `quote` field, not only its `evidence` text.
- `consensus` counts the lenses credited to a merged finding, not only its lead's lens.
- `added_lines` no longer mistakes an added line that begins `++ ` for a file header.
- A lens with a malformed finding, or an unanswered follow-up, makes the run incomplete.
- The opt-in ablation levers (`diff-anchor`, `verifier-evidence`, `severity-rubric`,
  `corroboration`) are not ported.

## `receipt/v1`

```json
{
  "body": {
    "schema": "receipt/v1",
    "kind": "review.verdict",
    "subject": {"head_sha": "<commit>", "base_sha": "<commit or empty>", "repo": "owner/name", "pr": 7},
    "diff_sha256": "<sha256 hex of the reviewed diff's UTF-8 bytes>",
    "lenses": ["<lens id>", "..."],
    "tier": "quick",
    "verdict": "clean | blocking",
    "findings": {
      "counts": {"blocking": 0, "advisory": 0, "rejected": 0, "unverified": 0, "duplicates": 0, "invalid": 0},
      "items": [{"id": "...", "hash": "<sha256 hex>", "severity": "...", "file": "...", "line": 41, "outcome": "confirmed | unverified | advisory | refuted | duplicate"}]
    },
    "reviewer": {"engine": "child | fake", "isolated": true, "models": {"<lens id>": "<model>"}},
    "inputs": {"lenses.toml": "<sha256 hex>", "prompts": "<sha256 hex>"},
    "parent": null,
    "key_id": "ed25519:<16 hex>",
    "issued_at": "YYYY-MM-DDTHH:MM:SSZ"
  },
  "digest": "<sha256 hex of canonical(body)>",
  "signature": {
    "alg": "ed25519",
    "key_id": "ed25519:<16 hex>",
    "public_key": "<base64 of 32 raw bytes>",
    "value": "<base64 of 64 raw bytes>"
  }
}
```

Schema: `schema/receipt.v1.schema.json`. `subject.pr` is present only when a PR number was given.
`findings.items[].hash` is `sha256("<file>[:<line>]\n<claim>")` (the `:<line>` part only when
line > 0). `verdict` is `blocking` exactly when `counts.blocking > 0`.

### What is signed

`signature.value` is a plain Ed25519 signature (RFC 8032, no prehash, no context) over
`canonical(body)`: the canonical JSON of the value of `body`, and nothing else. `digest` is the
SHA-256 of the same bytes. `digest` and `signature` are not part of the signed bytes.
`body.key_id` is, so a signature cannot be re-attributed to another key.

- Public key: the 32 raw bytes of RFC 8032, base64 with the standard alphabet and padding
  (44 characters). No PEM, no DER.
- Signature: the 64 raw bytes `R || S`, base64 with the standard alphabet and padding
  (88 characters).
- Key id: `ed25519:` followed by the first 16 lowercase hex characters of
  `sha256(raw public key)`.

### Canonical JSON

- UTF-8, no byte order mark, no trailing newline.
- Object keys sorted by Unicode code point, which is the order of their UTF-8 bytes.
- No whitespace: `,` between members, `:` between key and value.
- Strings: `"` and `\` escaped with a backslash; U+0008, U+000C, U+000A, U+000D, U+0009 as
  `\b \f \n \r \t`; any other code point below U+0020 as `\u00xx` with lowercase hex; everything
  else emitted raw, including non-ASCII and U+007F. `/` is not escaped.
- Numbers: integers only, decimal, no leading zeros, no exponent. A float is refused.

In Python: `json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`
encoded as UTF-8. In Rust: `serde_json::to_vec(&value)` for a `serde_json::Value` without the
`preserve_order` feature (maps are then `BTreeMap`).

### How to verify

1. Parse the receipt. Refuse top-level fields other than `body`, `digest`, `signature`.
2. Compute `message = canonical(body)`. Check `digest == sha256_hex(message)`.
3. Check `signature.alg == "ed25519"` and `signature.key_id == body.key_id`.
4. Look up the public key for `body.key_id` in **your own** trust store. Do not use
   `signature.public_key`: it is there for display. A receipt that verifies only against the key
   it carries proves nothing about who signed it.
5. Check that the key id matches the key: `"ed25519:" + sha256_hex(public_key)[..16]`.
6. Verify the Ed25519 signature over `message`.
7. Check `body.schema`, `body.kind`, that `verdict` agrees with `counts.blocking`, and that
   `subject.head_sha` and `diff_sha256` are the head and diff you are gating.
8. Refuse `reviewer.engine == "fake"` outside tests.

Vectors for a verifier in another language: `tests/fixtures/receipt-vector-blocking.json` and
`receipt-vector-clean.json`. Each holds the trusted public key, the key id, `canonical_body` (the
exact signed text) and the receipt. They are signed with the RFC 8032 section 7.1 TEST 3 key,
which is public and for tests only. The clean vector has non-ASCII text in `subject.repo`.
More canonical JSON vectors are in `tests/test_canonical.py`.

### Signing

`signer.Signer` has `public_key()` and `sign(message)`. Two implementations:

- `OpenSSLSigner` runs `openssl pkeyutl -sign -rawin` on a key made with
  `openssl genpkey -algorithm ed25519`. Used when `openssl` is on PATH.
- `PurePythonSigner` (`ed25519_ref.py`) is a pure-Python Ed25519 in the style of the RFC 8032
  reference code. It is the fallback for a machine without `openssl`. **It is not constant time**;
  prefer OpenSSL for signing. It is tested against the RFC 8032 section 7.1 vectors (TEST 1, 2, 3
  and SHA(abc)) and against OpenSSL in both directions.

Both read the same key file (unencrypted PKCS#8 PEM) and produce identical signatures, since
Ed25519 is deterministic. Verification runs in process with the pure-Python code: it touches no
secret.

## Third-party pieces replaced

The source pipeline is not standard-library only. Nothing third-party is kept.

| Source dependency | Here |
| --- | --- |
| PyYAML (`lenses.yaml`, repo tiers) | `tomllib`; the registry is `lenses.toml` |
| A JSON Schema validator | Hand-written checks in `findings.py`; the schema files are documentation |
| tree-sitter, linters and scanners (layer 0) | Not ported; each layer 0 stage is recorded as `skipped` |
| An Ed25519 library | The `openssl` program when present, else `ed25519_ref.py` |

`openssl` is an external program, not a Python dependency, and is optional.

## What is stubbed or missing

- **`ChildProcessModel` has never run against a real agent CLI.** Its command line and its output
  parser are tested with a fake runner. Its flags follow the source's child command; check them
  against the installed CLI before relying on it. It supervises by timeout only: the stall
  detector (`stall_s`) is in the registry and not enforced.
- **Layer 0** (structure digest, static analysers, facts, sandbox, language packs) is not ported.
- **Signing goes through the core** (`secrets.sign`), so the key bytes never reach the plugin
  process. Only a `signing_key_path` set by hand (outside the core) is read by the plugin itself.
  `receipt/v1` is unchanged: ed25519 is deterministic, and the two vector fixtures still verify.
- **`author_session` is whatever the caller passes.** The SDK does not give an action the session
  that invoked it, so the plugin cannot fill it in itself.
- The core has its own receipts (grants and decisions). `receipt/v1` here is a separate record
  with its own key; nothing ties the two together yet.
- Not ported: posting the verdict comment and commit status (the gate and forge plugins own
  those), review slots and admission, incremental batches, fix rounds, replay, per-finding content
  receipts, the alternative delegate transport, lens model routing overlays, live evidence.
- Lenses run one after another, not in parallel.

## Layout

```
main.py                 the shim: the only file that uses the SDK and the core's api
scenarios/              cases `rita test review` runs through the real plugin host
plugin.toml             manifest
lenses.toml             lens registry, stages, tiers, blocking profile
lenses/<id>.md          12 lens prompts, verifier.md, synthesizer.md
schema/                 review-finding.v1 and receipt.v1 JSON Schemas
rita_review/            actions, pipeline, lens, stages, model, registry, findings, classify,
                        precision, receipt, signer, ed25519_ref, canonical, exitcodes
tests/                  unit tests, the Review scenario, fixtures and cross-language vectors
```
