# learn

Consumes scrubbed session outcomes at session end, mines candidate lessons, gates each one on the
scenarios, and writes a proposal for the ones that do no harm. It is strictly propose-only: it
never changes policy, profiles, rules or any config. A person (or `rita share`) acts on a proposal.

Python 3.13, standard library only. On-demand tier; never on the prompt path.

## Flow

| Step | Module | Rule |
| --- | --- | --- |
| Scrub | `rita_learn/scrub.py`, the SDK's `rita_mask` | Positive allow-list per record schema (`session_outcome/v1`, `lesson/v1`, `feedback/v1`). A field that is not listed, or whose value has the wrong shape, is dropped. Map keys must be plain identifiers (no dots, slashes or `@`). Free text (a lesson, 500 chars) is kept only when the residual leak audit finds nothing |
| Mine | `rita_learn/mine.py` | Deterministic, no model: recorded lessons; a rule that denies in 3 or more sessions; an error key in 3 or more sessions; route statistics after 5 trials; a prompt fingerprint in 3 or more sessions |
| Allow-list | `rita_learn/allowlist.py` | A candidate may touch only the fields or directories listed for its kind. Policy, guardrails, masking, budgets, profiles, targets and `orgs/` are on no list. Checked before any scenario runs |
| Gate | `rita_learn/gate.py` | Keep only if no gate scenario fails and `after >= before` exactly. A replay, where given, must add no new failure; without one the decision says `replay: not_available`. Every decision goes on the timeline; only a kept (or operator-forced) candidate becomes a proposal |
| Store | `rita_learn/store.py` | The only write path: `<state>/learn/{records.jsonl, decisions.jsonl, proposals/<id>.json}`. It refuses any path outside its root |

A proposal (`proposal/v1`) holds the `candidate/v1`, its `learn.decision/v1` (before, after,
per-scenario deltas, verdict) and `status = "accepted"` (accepted by the gate). `plugins/share`
reads this file format, read-only.

## Events and actions

| Name | What it does |
| --- | --- |
| event `post_tool` | Counts the tool call (and a failed one) for the session, by hashed session id. A call to a tool named `remember` (or `...__remember`) is a lesson: `tool_input.lesson` is scrubbed and stored |
| event `session_end` | Builds the `session_outcome/v1` record from those counts, scrubs and stores it, then mines and gates if a scorer is configured. Always replies with no opinion |
| action `ingest` | `{"records": [...]}`: scrub and store; returns counts only |
| action `run` | Mine and gate; returns the decisions |
| action `list` / `decisions` | Read proposals / the timeline |
| action `force` | `{"candidate", "operator", "reason"}`: record a change as `forced`. Still allow-listed |

```toml
[plugins]
enable = ["learn"]
[switches]
learn = "enforce"
[config.learn]
profile = "personal"                              # the name findings are filed under
scorer_command = ["python3", "path/to/scorer"]    # the scenario runner; without it nothing is proposed
```

Example: `rita plugin invoke learn list`.

## Test

```sh
target/release/rita test learn                    # 26 unit tests and 5 scenarios through the real plugin host
tests/e2e/run.py 60-learn-share                   # a session through the daemon to a proposal and a draft pull request
```

No network and no model. Seeded red: a record with a planted key and a planted personal hostname
(shown present in the raw record, absent from everything stored); a lower score records no
proposal; a `policy.*` candidate is rejected with zero scorer calls; the store refuses a path
outside its root; a static check finds file writes only in `store.py`.

## What the core gives it, and what is missing

- `main.py` is the only file that speaks the protocol (on `sdk/python`). State is
  `<state>/plugins/learn` (`paths.get state`).
- At `session_end` the core sends `input.summary` (counts and ids from the audit record: prompts,
  tool calls, denies by rule, grants, routes, model calls and cost, errors; no text) and
  `input.reason` (`closed`, `idle`, `process_gone` or `daemon_restart`). When the summary is there
  it fills `session_outcome/v1` (prompts, tool_calls, denies, grants, errors, usd, seconds, and the
  most used route). Without it (an older core, or a test) the plugin falls back to its own counts
  of tool calls and tool errors. Corrections and interruptions are still not seen.
- No scenario runner exists yet. `scorer_command` is any command that reads `{"candidate": ...}`
  on stdin and prints `{"total", "scenarios": {id: {"score", "passed", "gate"}}}`; tests use
  `tests/fake_scorer.py`. The scorer must evaluate the candidate in its own sandbox: this plugin
  never applies one.
- The gate runs inside `session_end`, bounded by the plugin's 30 s deadline. With a slow scorer, leave
  `scorer_command` unset is not an option yet: there is no separate switch for gating at session end.
- The leak audit is `rita_mask.leaks(text, strict=True)` from the SDK: the pattern table the
  built-in `mask` guard compiles in, so the two cannot drift ("Masking" in `proto/README.md`).
- No model proposer, no `feedback/v1` mining, no replay harness (the hook exists and is tested
  with a fake).
