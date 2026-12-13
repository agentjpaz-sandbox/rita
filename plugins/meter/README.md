# meter

One spend ledger. Every model call, from any plugin, becomes one meter row. The ledger answers
the Usage page's questions and the daily budget check.

Calls reach it two ways. A plugin that reports a call to the core (`meter.record`) is priced by
the core; this plugin pulls those rows through the `meter.rows` verb before every read (keyed
`core:<id>`, so never twice) and keeps the core's figure. A record with more detail than the core
takes (cache tokens, billing kind, duration) is sent to `ingest` and priced from `prices.toml`.

## The rule: missing data is never headroom

- **Unknown model: null cost, flagged, never zero.** A call whose model has no price row is
  still recorded, with its token counts, a `NULL` cost and the flag `unknown_model`. On `api`
  billing that null is `usd` itself.
- **Stale or missing spend is over budget, not under.** `budget` answers `over_budget: true`
  unless the ledger proves there is room. It is over when: there is no positive cap
  (`budget_missing`), the ledger or price table cannot be read (`ledger_unreadable`), no feeder
  has ever synced (`spend_missing`), the last sync is older than `max_spend_age_s`, default 900
  (`spend_stale`), a sync is future-dated (`spend_future`), any call today has a null `usd`
  (`unpriced_calls`), or spend has reached the cap (`over_budget`). Every answer carries a `fix`.

A quiet hour and a dead feeder look the same from inside the ledger, so freshness is explicit:
each `ingest` counts as a sync for its source, a successful pull from the core is a sync for
`core`, and a feeder with nothing new calls `heartbeat`. `core` is always required; every source
in `required_sources` must be fresh too. One live feeder does not vouch for another. If the
core's meter cannot be read the answer is over budget at once.

The core applies the same rule to its own rows: an unpriced call makes the day's budget unknown
and tool calls are denied (`budget-unknown`) until `prices.toml` in the config directory has the
model and the daemon is restarted, which reprices the day's rows.

## The meter row

```
id, ts, session_id, run_id, trace_id, call_id, plugin, purpose,
provider, model_key, model_id, billing ("api" | "plan" | "self_hosted"),
tokens_in_uncached, tokens_cache_read, tokens_cache_write, tokens_out, tokens_reasoning,
usd, equivalent_usd, estimate, price_source ("table" | "assumed" | "zero-cost" | "unknown"),
price_table_version, duration_ms, outcome, flags, ingested_at
```

| Billing | `usd` | `equivalent_usd` |
| --- | --- | --- |
| `api` | table price; null when unknown | null |
| `plan` | 0.0 (no per-token bill) | list-price figure, `estimate = true`; null when unknown |
| `self_hosted` | 0.0 | notional table price when there is one |

Budgets sum `usd` only. Usage reports `usd` and `equivalent_usd` as separate columns and never
adds them. `model_key` (the alias) and `model_id` (the vendor id) are both stored.
`tokens_in_uncached` excludes cached input; reasoning tokens are already inside `tokens_out`.
Billing that is absent or unrecognised is treated as `api` and flagged `billing_assumed`. Missing
or malformed token counts give a null cost and `usage_missing`. A future `ts` is clamped to now
(`ts_clamped`) so the call counts today. A repeated `call_id` is not inserted twice.

## Prices (`prices.toml`)

Data, not code: `version`, a required `as_of` date, and `[models.<alias>]` rows with
`input_per_mtok`, `output_per_mtok`, `cache_read_per_mtok`, `cache_write_per_mtok`, `source`.
A table without `as_of` does not load. Every row records `version@as_of`. An operator overlay
(`prices_overlay` in config, same format, its own `as_of`) replaces rows; the table's `as_of` is
then the older of the two. A row with no cache rate charges cached tokens at the full input rate
and flags `cache_price_assumed`. The bundled figures mirror the core's alias table and are
placeholders (`source = "assumed"`), not a provider's price list.

## Actions (no events)

| Action | Args | Result |
| --- | --- | --- |
| `ingest` | `record` or `records`, optional `plugin`, `source` | id, `usd`, `equivalent_usd`, `known_model`, `flags` |
| `heartbeat` | `source` | `synced_at` |
| `sync` | | pulls the core's meter rows: `pulled`, `ingested`, `repriced` |
| `usage` | `group_by` (any of `plugin`, `model`, `purpose`, `day`), `since_day`, `until_day` | `groups`, `totals`, price table version, sync times |
| `budget` | optional `budget_usd_per_day` (can lower the configured cap, never raise it) | `over_budget`, `reason`, `fix`, `spent_usd`, `remaining_usd` |
| `rows` | `limit` | newest rows |
| `prices` | | the table, `as_of`, `age_days` |
| `reprice` | `since_day`, `until_day` (default today) | prices this ledger's own rows flagged `unknown_model` (core rows are repriced by the core and arrive on the next sync); never rewrites a priced row |

Config (`[config.meter]`, through `config.get`): `budget_usd_per_day`, `max_spend_age_s`,
`required_sources`, `db_path`, `prices_overlay`. Days are UTC.

## Storage

`meter/store.py` defines the interface (`add`, `rows`, `spend`, `update`, `get_meta`,
`set_meta`) with `MemoryStore` (the fake) and `SqliteStore` (standard library). `SqliteStore`
takes a path or an open `sqlite3.Connection` and a table name, so the ledger can live in the
core's database beside its other tables. One test suite runs against both stores.

## Test

```sh
target/release/rita test meter      # unit tests and scenarios/
tests/e2e/run.py 18-one-ledger     # the real daemon: a reported call lands in usage; stale and unpriced are over
```

Standard library only; no network, no provider calls. Seeded-red tests:
`test_red_pricing_an_unknown_model_at_zero_would_hide_it` and
`test_red_ignoring_staleness_would_report_under_budget` in `tests/test_ledger.py` each install
the bug and show the budget check wrongly pass.

## Stubbed or open

- Nothing calls a model or a provider billing API.
- No transcript or delegate-log readers: turning an agent's usage records into `ingest` calls is
  the adapter's job.
- The core enforces the budget on `meter.record` calls only. A record sent straight to `ingest`
  counts in this plugin's `budget` answer, not in the core's deny.
- Two price files: the core's (aliases, input and output) and this one (cache rates, `as_of`).
  The cap is likewise read twice: `[dials]` by the core, `[config.meter]` here.
- Only the daily cap. Per-run and monthly caps, and the cost-floor check, are not here.
- `usage` aggregates in Python over the rows in range, and each read pulls the core's new rows.
