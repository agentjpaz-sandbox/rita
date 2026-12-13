"""The meter: ingest model-call records into the single row format, answer usage queries, and
check the daily budget. No wire protocol here.

The row (store.COLUMNS):

    id, ts, session_id, run_id, trace_id, call_id, plugin, purpose,
    provider, model_key, model_id, billing ("api" | "plan" | "self_hosted"),
    tokens_in_uncached, tokens_cache_read, tokens_cache_write, tokens_out, tokens_reasoning,
    usd, equivalent_usd, estimate, price_source ("table" | "assumed" | "zero-cost" | "unknown"),
    price_table_version, duration_ms, outcome, flags, ingested_at

Money rules:
- `usd` is money billed per token. Budgets sum `usd` and nothing else.
- billing "api":         usd = table price; equivalent_usd null.
- billing "plan":        usd = 0.0 (a plan has no per-token bill); the list-price figure goes in
                         equivalent_usd with estimate = true. The two are never added.
- billing "self_hosted": usd = 0.0; equivalent_usd = the notional table price when there is one.
- A model with no price row: the cost is NULL and the row is flagged `unknown_model`. On "api"
  billing that null is `usd` itself. It is never recorded as zero.
- A call with no usable token counts: same nulls, flag `usage_missing`.
- Billing absent or unrecognised is treated as "api" (the one that counts) and flagged.

Budget rule: the check answers "over budget" unless it can prove otherwise. Spend that is
unreadable, never synced, stale, future-dated or partly unpriced is over budget.
"""
import json
import math
import time
from datetime import date, datetime, timedelta, timezone

from .pricing import TOKEN_FIELDS, Priced

BILLING = ("api", "plan", "self_hosted")
GROUP_KEYS = ("plugin", "model", "purpose", "day")
DEFAULT_MAX_SPEND_AGE_S = 900.0
SKEW_S = 60.0
SYNC_KEY = "sync"
CORE_CURSOR_KEY = "core_cursor_ms"
CORE_PREFIX = "core:"
_NOT_CORE = object()
_TEXT = ("session_id", "run_id", "trace_id", "call_id", "plugin", "purpose", "provider", "model_key", "model_id", "outcome")
_SUMS = TOKEN_FIELDS + ("tokens_reasoning",)


class BadRecord(ValueError):
    pass


def day_of(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def day_bounds(day):
    """[start, end) epoch seconds of a UTC day given as YYYY-MM-DD."""
    start = datetime.combine(date.fromisoformat(day), datetime.min.time(), timezone.utc)
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def _count(value):
    """A token count, or None when it is not a non-negative whole number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    if value < 0 or value != int(value):
        return None
    return int(value)


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


class Meter:
    def __init__(self, store, prices, clock=time.time):
        self.store = store
        self.prices = prices
        self.clock = clock

    # -- ingestion -------------------------------------------------------------------------

    def build_row(self, record, plugin=None, now=None, core_usd=_NOT_CORE):
        """Normalise and price one model-call record. Raises BadRecord only for a non-object.
        `core_usd` is given for a row the core already priced (None: the core had no price):
        the core's figure is kept, so one call never has two prices."""
        if not isinstance(record, dict):
            raise BadRecord("a model-call record must be an object")
        now = self.clock() if now is None else now
        flags = []
        row = {key: (str(record[key]) if record.get(key) not in (None, "") else None) for key in _TEXT}
        if plugin:
            row["plugin"] = str(plugin)  # the caller's identity, as the core knows it, wins

        ts = _number(record.get("ts"))
        if ts is None:
            ts = now
        elif ts > now + SKEW_S:
            # A future-dated call would fall outside today's budget window and hide its spend.
            ts = now
            flags.append("ts_clamped")
        row["ts"] = ts
        row["ingested_at"] = now
        row["duration_ms"] = _number(record.get("duration_ms"))

        billing = record.get("billing")
        if billing not in BILLING:
            billing = "api"
            flags.append("billing_assumed")
        row["billing"] = billing

        usage_ok = True
        for field in _SUMS:
            raw = record.get(field)
            count = _count(raw)
            required = field in ("tokens_in_uncached", "tokens_out")
            if count is None and (required or raw is not None):
                usage_ok = False
            row[field] = count if count is not None else (None if required or raw is not None else 0)
        if not usage_ok:
            flags.append("usage_missing")

        if core_usd is _NOT_CORE:
            priced = self.prices.price(row["model_key"], row["model_id"], {f: row[f] for f in TOKEN_FIELDS})
            version = self.prices.table_version
        else:
            known = _number(core_usd) is not None
            priced = Priced(core_usd if known else None, known, "core" if known else "unknown", row["model_key"], () if known else ("unknown_model",))
            version = "core"
        flags.extend(priced.flags)
        cost = priced.cost if usage_ok else None
        if priced.known and row["model_key"] is None:
            row["model_key"] = priced.model_key

        if billing == "api":
            row["usd"], row["equivalent_usd"] = cost, None
            row["estimate"] = priced.source == "assumed"
            row["price_source"] = priced.source
        elif billing == "plan":
            row["usd"], row["equivalent_usd"] = 0.0, cost
            row["estimate"] = True
            row["price_source"] = priced.source
        else:
            row["usd"], row["equivalent_usd"] = 0.0, cost
            row["estimate"] = cost is not None
            row["price_source"] = "zero-cost" if priced.known else "unknown"
        row["price_table_version"] = version
        row["flags"] = list(dict.fromkeys(flags))
        return row

    def ingest(self, record, plugin=None, source=None):
        row = self.build_row(record, plugin=plugin)
        row_id, inserted = self.store.add(row)
        self.heartbeat(source or row["plugin"] or "", now=row["ingested_at"])
        return {
            "id": row_id,
            "duplicate": not inserted,
            "usd": row["usd"],
            "equivalent_usd": row["equivalent_usd"],
            "known_model": "unknown_model" not in row["flags"],
            "flags": row["flags"],
            "price_table_version": row["price_table_version"],
        }

    def ingest_many(self, records, plugin=None, source=None):
        out = []
        for i, record in enumerate(records):
            try:
                out.append(self.ingest(record, plugin=plugin, source=source))
            except BadRecord as e:
                out.append({"error": {"code": "bad_record", "message": f"records[{i}]: {e}"}})
        return out

    def reprice(self, since_day=None, until_day=None):
        """Price rows that were recorded with an unknown model, now that the table may know it.
        Only rows flagged `unknown_model` are touched; a priced row is never rewritten."""
        now = self.clock()
        until_day = until_day or day_of(now)
        since_day = since_day or until_day
        since, until = day_bounds(since_day)[0], day_bounds(until_day)[1]
        repriced = still_unknown = 0
        for row in self.store.rows(since=since, until=until):
            if "unknown_model" not in row["flags"] or str(row["call_id"] or "").startswith(CORE_PREFIX):
                continue  # a row the core priced is repriced by the core, and arrives through sync_core
            new = self.build_row(row, now=max(now, row["ts"]))
            if "unknown_model" in new["flags"]:
                still_unknown += 1
                continue
            keep = [f for f in row["flags"] if f != "unknown_model"]
            changes = {k: new[k] for k in ("usd", "equivalent_usd", "estimate", "price_source", "price_table_version", "model_key")}
            changes["flags"] = list(dict.fromkeys(keep + new["flags"] + ["repriced"]))
            self.store.update(row["id"], changes)
            repriced += 1
        return {"repriced": repriced, "still_unknown": still_unknown, "since_day": since_day, "until_day": until_day}

    # -- the core's meter -----------------------------------------------------------------

    def _pending_core(self):
        """This ledger's rows for core calls that still have no price, by call_id."""
        since = day_bounds(day_of(self.clock()))[0] - 86400
        return {
            r["call_id"]: r
            for r in self.store.rows(since=since)
            if "unknown_model" in r["flags"] and str(r["call_id"] or "").startswith(CORE_PREFIX)
        }

    def core_since_ms(self):
        """From when to ask the core for its meter rows: the cursor, or earlier when a row
        recorded without a price may have been priced since."""
        cursor = _number(json.loads(self.store.get_meta(CORE_CURSOR_KEY) or "0"))
        times = [int(r["ts"] * 1000) for r in self._pending_core().values()]
        return int(min([cursor or 0, *times]))

    def sync_core(self, core_rows):
        """Take the core's meter rows (as its `meter.rows` verb returns them) into the ledger.
        Idempotent: a core row is keyed `core:<id>`. A row that was unpriced and now has a price
        is updated; nothing else is ever rewritten. A successful sync is a heartbeat for `core`."""
        if not isinstance(core_rows, list):
            raise BadRecord("the core's meter rows must be a list")
        pending = self._pending_core()
        ingested = repriced = 0
        cursor = _number(json.loads(self.store.get_meta(CORE_CURSOR_KEY) or "0")) or 0
        for c in core_rows:
            if not isinstance(c, dict) or _number(c.get("id")) is None or _number(c.get("ts_ms")) is None:
                raise BadRecord("a core meter row needs id and ts_ms")
            call_id = f"{CORE_PREFIX}{int(c['id'])}"
            row = self.build_row(
                {
                    "ts": c["ts_ms"] / 1000.0, "call_id": call_id, "session_id": c.get("session"), "plugin": c.get("plugin"),
                    "purpose": c.get("purpose"), "model_key": c.get("model"),
                    "billing": "plan" if c.get("list_price") else "api",
                    "tokens_in_uncached": c.get("input_tokens"), "tokens_out": c.get("output_tokens"),
                },
                core_usd=c.get("usd"),
            )
            cursor = max(cursor, c["ts_ms"])
            if call_id in pending:
                if "unknown_model" not in row["flags"]:
                    changes = {k: row[k] for k in ("usd", "equivalent_usd", "estimate", "price_source", "price_table_version")}
                    changes["flags"] = [f for f in pending[call_id]["flags"] if f != "unknown_model"] + ["repriced"]
                    self.store.update(pending[call_id]["id"], changes)
                    repriced += 1
                continue
            ingested += self.store.add(row)[1]
        self.store.set_meta(CORE_CURSOR_KEY, json.dumps(int(cursor)))
        self.heartbeat("core")
        return {"pulled": len(core_rows), "ingested": ingested, "repriced": repriced}

    # -- freshness -------------------------------------------------------------------------

    def _syncs(self):
        raw = self.store.get_meta(SYNC_KEY)
        if raw is None:
            return {}
        try:
            doc = json.loads(raw)
        except ValueError:
            return {}
        return {str(k): float(v) for k, v in doc.items() if _number(v) is not None} if isinstance(doc, dict) else {}

    def heartbeat(self, source="", now=None):
        """A feeder says: everything I know up to now is in the ledger (even if that is nothing
        new). Without it, a quiet hour and a dead feeder look the same, and both read as stale."""
        now = self.clock() if now is None else now
        syncs = self._syncs()
        syncs[str(source or "")] = now
        self.store.set_meta(SYNC_KEY, json.dumps(syncs))
        return {"source": str(source or ""), "synced_at": now}

    # -- queries ---------------------------------------------------------------------------

    def rows(self, limit=100, since=None, until=None):
        return self.store.rows(since=since, until=until, limit=limit, newest_first=True)

    def usage(self, group_by=("day",), since_day=None, until_day=None):
        """Totals per group over [since_day, until_day], both inclusive UTC days (default: the
        last seven, ending today). `usd` and `equivalent_usd` are separate columns and are never
        added; a group with unpriced calls says so, and its usd is a floor, not a total."""
        group_by = tuple(group_by or ("day",))
        unknown = [g for g in group_by if g not in GROUP_KEYS]
        if unknown or len(set(group_by)) != len(group_by):
            raise ValueError(f"group_by must be distinct keys from {', '.join(GROUP_KEYS)}")
        now = self.clock()
        until_day = until_day or day_of(now)
        since_day = since_day or (date.fromisoformat(until_day) - timedelta(days=6)).isoformat()
        since, until = day_bounds(since_day)[0], day_bounds(until_day)[1]
        if until <= since:
            raise ValueError("since_day is after until_day")

        def blank():
            return dict(
                calls=0, usd=0.0, equivalent_usd=0.0, unpriced_calls=0, unknown_model_calls=0,
                estimated_calls=0, flagged_calls=0, **{f: 0 for f in _SUMS},
            )

        groups, totals = {}, blank()
        for row in self.store.rows(since=since, until=until):
            dims = {
                "plugin": row["plugin"] or "",
                "model": row["model_key"] or row["model_id"] or "",
                "purpose": row["purpose"] or "",
                "day": day_of(row["ts"]),
            }
            key = tuple(dims[g] for g in group_by)
            for acc in (groups.setdefault(key, blank()), totals):
                acc["calls"] += 1
                acc["usd"] += row["usd"] or 0.0
                acc["equivalent_usd"] += row["equivalent_usd"] or 0.0
                acc["unpriced_calls"] += row["usd"] is None
                acc["unknown_model_calls"] += "unknown_model" in row["flags"]
                acc["estimated_calls"] += bool(row["estimate"])
                acc["flagged_calls"] += bool(row["flags"])
                for f in _SUMS:
                    acc[f] += row[f] or 0

        def finish(acc):
            acc["usd"], acc["equivalent_usd"] = round(acc["usd"], 6), round(acc["equivalent_usd"], 6)
            acc["usd_complete"] = acc["unpriced_calls"] == 0
            return acc

        return {
            "since_day": since_day,
            "until_day": until_day,
            "group_by": list(group_by),
            "groups": [dict(zip(group_by, key), **finish(acc)) for key, acc in sorted(groups.items())],
            "totals": finish(totals),
            "price_table": {"version": self.prices.table_version, "as_of": self.prices.as_of.isoformat()},
            "synced": self._syncs(),
            "now": now,
        }

    # -- budget ----------------------------------------------------------------------------

    def budget(self, budget_usd_per_day, max_age_s=DEFAULT_MAX_SPEND_AGE_S, required_sources=()):
        """May another call be paid for today (UTC)? `over_budget` is True unless the ledger
        proves there is room. `reason` is one of: ok, over_budget, budget_missing,
        ledger_unreadable, spend_missing, spend_stale, spend_future, unpriced_calls."""
        now = self.clock()
        out = {
            "over_budget": True, "reason": "", "fix": "", "day": day_of(now), "now": now,
            "budget_usd_per_day": None, "spent_usd": None, "remaining_usd": None, "calls": None,
            "unpriced_calls": None, "spend_age_s": None,
        }

        def over(reason, fix):
            out.update(reason=reason, fix=fix)
            return out

        cap = _number(budget_usd_per_day)
        if cap is None or cap <= 0:
            return over("budget_missing", "set budget_usd_per_day to a positive number; no cap is not unlimited spend")
        out["budget_usd_per_day"] = cap
        max_age = _number(max_age_s)
        if max_age is None or max_age <= 0:
            max_age = DEFAULT_MAX_SPEND_AGE_S
        try:
            syncs = self._syncs()
            spend = self.store.spend(*day_bounds(out["day"]))
            spent, calls, unpriced = float(spend["usd"]), int(spend["calls"]), int(spend["unpriced"])
            if not math.isfinite(spent) or spent < 0:
                raise ValueError("the spend total is not a finite, non-negative number")
        except Exception as e:
            return over("ledger_unreadable", f"the spend ledger could not be read ({type(e).__name__}); repair it before spending")
        out.update(spent_usd=round(spent, 6), calls=calls, unpriced_calls=unpriced, remaining_usd=round(cap - spent, 6))

        wanted = [str(s) for s in required_sources or ()]
        times = [syncs.get(s) for s in wanted] if wanted else ([max(syncs.values())] if syncs else [None])
        if any(t is None for t in times):
            missing = [s for s in wanted if s not in syncs]
            who = f" from {', '.join(missing)}" if missing else ""
            return over("spend_missing", f"no spend sync has been recorded{who}; the feeder must ingest or send a heartbeat")
        if any(t > now + SKEW_S for t in times):
            return over("spend_future", "the last spend sync is dated in the future; check the clocks")
        age = now - min(times)
        out["spend_age_s"] = round(max(0.0, age), 3)
        if age > max_age:
            return over("spend_stale", f"spend data is {age:.0f}s old (limit {max_age:.0f}s); the feeder must ingest or send a heartbeat")
        if unpriced:
            return over("unpriced_calls", f"{unpriced} call(s) today have no price, so today's spend is unknown; add the model to the price table")
        if spent >= cap:
            return over("over_budget", f"today's spend ${spent:.4f} has reached the cap ${cap:.2f}")
        out.update(over_budget=False, reason="ok")
        return out
