# Findings

The shared record of what forks learned. One directory per finding, one line per entry in the index
at the end of this file. `rita share` writes both; a person reviews and merges the pull request.

A finding states where it was observed, the evidence and the proposed change, so another fork can
adopt it or decline it. Findings use canonical names only (no theme words) and hold counts, never
session ids, prompts, transcripts, hostnames, people or anything from an organisation module.

## Format

```
findings/<date>-<slug>/
├── finding.toml     # the machine-read entry
├── README.md        # Summary, Evidence, Proposed change, Eval result, Provenance, How to adopt or decline
├── candidate.json   # the candidate the gate tested; evidence reduced to a count
└── scores.json      # before and after, per-scenario deltas, replay counts, verdict
```

```toml
[finding]
schema = 1
id = "2026-12-12-schema-questions-to-lookup"    # equals the directory name
title = "Send schema questions to the no-model lookup"
date = "2026-12-12"                             # equals the directory's date prefix
kind = "routing_rule"       # routing_rule | route_stats | router_model | lesson | skill_text | scenario | script
status = "proposed"         # proposed | adopted | declined (set by the upstream reviewer)

[observed]
profile = "personal"        # a profile name; never a device, host or person
sessions = 14               # a count, not ids
rita_version = "0.6.0"

[evidence]
before = 0.81
after = 0.86
gate_scenarios_failed = 0
replayed_runs = 212         # omitted when no replay harness was available
replay_new_failures = 0
verdict = "kept"            # kept | forced

[change]
files = ["plugins/routers/scout/rules.toml"]    # never under orgs/ or findings/
applies = "auto_after_gate"                     # or pr_only

[provenance]
candidate = "3f1c2a9b7d5e4f60"                  # the candidate id
proposal_sha256 = "…"       # hash of the local proposal record; the record itself stays on the device
content_sha256 = "…"        # hash of every other file in this directory
```

## Rules a finding must pass

`rita share` checks these before anything is written, and `python3 -m rita_share --check <dir>`
(in `plugins/share`) checks them again on any directory:

- `finding.toml` parses; `id` equals the directory name; `date` is its prefix; `kind` and `status` are known.
- No path under `orgs/`, in the directory or in `change.files`. Organisation findings stay in `orgs/<org>/findings/`.
- No file over 256 KB.
- The leak audit finds nothing in any file, and no file holds an identifier on the organisation deny-list.
- `provenance.content_sha256` matches the directory's content.

Branches are named `findings/<profile>/<slug>`. Pull requests are opened as drafts; nothing in the
share path can merge one.

## Index

