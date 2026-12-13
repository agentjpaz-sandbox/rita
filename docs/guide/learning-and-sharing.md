# Learning and sharing

rita can learn from past sessions by proposing small changes, and share what it learned as a pull request. It never applies a change to policy on its own.

This is in progress on branches (phase 6) and not on `main` yet. See [status.md](../status.md).

![From a session to a draft pull request](../diagrams/learn-share.svg)

## What is captured

At the end of a session rita keeps a scrubbed outcome: the route taken, the cost, questions asked, denies and grants, errors. These are counts, ids and fingerprints. Prompt text is masked before anything is stored, and raw session data never leaves the device.

## The eval gate

1. Take one candidate change and save the current settings.
2. Apply it and run the scenarios.
3. Keep it only if no scenario fails and no score drops. Otherwise restore and mark it rejected.
4. Write the decision down.

A candidate may touch only an allowed list of fields.

## What learning may change

| Kind of change | How it lands |
| --- | --- |
| A routing rule or routing statistics | A proposal, after the eval gate |
| Skill or rule text, a new scenario, a script | A pull request; a person merges |
| Policy, guardrails, masking, budget caps | Never changed by learning |

A proposal is never applied automatically. An operator can force one, and it is recorded as forced.

## `rita share`

One command takes an accepted proposal to a findings directory on its own branch and opens a draft pull request. It cannot merge anything.

- It runs a leak check and an organisation-identifier check first.
- Anything under `orgs/` is refused. A lesson is made general first, or it stays inside the organisation.
- Each finding says where it was seen, the evidence and the change, so others can adopt it or decline it.
