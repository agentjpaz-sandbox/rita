`rita: e2e | daemon up | 1 pending | $1.25/$5.00`

## Loaded
- profile: `e2e` (chain: minimal -> e2e)
- daemon: up (pid 4242)

| plugin | switch | required | state |
| --- | --- | --- | --- |
| permission-floor | enforce | yes | builtin |
| gitguard | enforce | yes | builtin |

- switched off: review

## Grants
- pending: 1, active: 1

| id | grant | rule | session | requested | reason |
| --- | --- | --- | --- | --- | --- |
| `g-7f3a` | publish | no-publish | s-1 | 2025-12-12 12:00:00Z | Publishing a package is visible to everyone and hard to take back. |

Approving is the operator's: in your own terminal, `rita grant approve <id>` (or `rita grant deny <id>`). Claude cannot approve, and must not try.
Console (loopback): http://127.0.0.1:7482

Recent denies:
- #9 2025-12-12 11:58:20Z Bash `no-rm-rf-scratch`: Recursive delete of the scratch tree.

## Spend today (UTC)
- metered: $1.25
- budget: $5.00 per day, $3.75 left (25% used)
