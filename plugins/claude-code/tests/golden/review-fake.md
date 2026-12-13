> **FAKE MODEL.** This verdict came from the review plugin's scripted fake model (`model = "fake"` in the profile), not from a real reviewer. It proves the pipeline runs; it says nothing about this diff, and a gate must refuse its receipt.

## Review of the working tree on <head>: blocking
- tier: quick, engine: fake, complete: True, exit 10 (blocking findings)
- findings: advisory 0, blocking 1, duplicates 0, invalid 0, rejected 0, unverified 0

| severity | where | outcome | finding |
| --- | --- | --- | --- |
| critical | src/pay.py:42 | verified | Untrusted input is passed to eval, so a caller can run arbitrary code. |

Receipt: `<receipt>`
The diff is the working tree against HEAD; the receipt names HEAD, so it vouches for this diff only, not for a commit until the change is committed and reviewed again.
