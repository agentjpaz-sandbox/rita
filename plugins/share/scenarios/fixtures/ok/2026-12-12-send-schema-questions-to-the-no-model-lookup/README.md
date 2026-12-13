# Send schema questions to the no-model lookup

## Summary

A lesson recorded during a session.

## Evidence

Observed under the profile `personal`, in 1 session record(s). Counts only: no session id, prompt or transcript is part of a finding.

## Proposed change

Kind: `lesson`.

- `lessons.schema-lookup.status` = `"active"`
- `lessons.schema-lookup.text` = `"Send schema questions to the no-model lookup."`

## Eval result

| | Score |
| --- | --- |
| Before | 0.8 |
| After | 0.8 |

Gate scenarios failed: 0. Replay: no replay harness was available. Verdict: `kept`.

## Provenance

Candidate `38c26a0588f499a7`. sha256 of the local proposal record: `76311f249d037c9271ead83696c9b9c152298f9694fc59904a2957f9d3bca3ec`. The hash of this directory's content is `content_sha256` in `finding.toml`.

## How to adopt or decline

Adopt: apply the change above in your own fork and run your scenarios. Decline: set `status = "declined"` in `finding.toml` with a line saying why.
