# Usage, budgets and dials

What rita costs, what the work costs, and the settings that trade one against the other.

## One ledger

![Metering and the budget check](../diagrams/metering-budget.svg)

Every model call is priced and written to one ledger before it returns. Prices come from one table in the core, keyed by model alias (`local`, `fast`, `balanced`, `deep`), not from each plugin's settings.

| Part | State |
| --- | --- |
| The meter, the price table and budgets in the core | Built |
| Usage by plugin, model and day in the console | Planned (phases 2 and 3) |
| Routers and the capacity ("headroom") meter | In progress on branches (phase 3) |

## Budgets

- A call that would go over the cap is refused, and the run ends as `over_budget`.
- **Missing data is never headroom.** If the reading is stale or missing, the answer is "stop", not "go".
- Nothing automated can raise a budget. That is a standing change and needs the operator; see [approvals](approvals.md).

## `rita inspect`

```sh
rita inspect             # what is loaded, what it blocks, what it costs
rita inspect --explain   # advice from the record
```

`inspect` reports, for every installed piece: the rules in effect and which layer they come from, the context tokens it adds to a session, and its declared cost. `--explain` answers three questions from the audit record: which rules never fire, which fire and are always granted, and which plugins cost tokens without being used.

## Switches

Every feature has one switch with three settings.

| Setting | Meaning |
| --- | --- |
| `off` | Not called. A missing setting means off, with an alert |
| `shadow` | Called and recorded, but its answer is not applied |
| `enforce` | Its answer is applied |

A child profile can move a switch towards `enforce`, never back.

## Dials

A dial is a named preset over ordinary settings, so its effect can be read and compared.

| Dial | Low end | High end |
| --- | --- | --- |
| Guardrails | Core rules only | All profile guards required; asks become denies |
| Autonomy | Ask before each risky step | Check once at the start, then run |
| Budget | Tight caps per run and per day | Loose caps, still under a hard total |
| Context | Rules and skills loaded on demand | Everything loaded at the start |
| Routing | Always the default model | The cheapest route the router trusts |
| Learning | Off | Propose, and apply after tests pass |

Planned: today dials in a profile are read and shown by `rita profile show`, but nothing acts on them. The console's Dials page is phase 3.
