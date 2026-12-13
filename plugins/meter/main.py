#!/usr/bin/env python3
"""meter: the wire side. Actions through the SDK; all logic is in `meter/`.

The core's own meter rows (every `meter.record` call any plugin makes) are pulled into this
ledger through the `meter.rows` api verb before each read, so there is one place to ask.
"""
import os
import sys
from datetime import datetime, timezone

import rita_sdk as rita

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from meter.ledger import BadRecord, Meter  # noqa: E402
from meter.pricing import PriceError, PriceTable  # noqa: E402
from meter.store import SqliteStore  # noqa: E402


def config():
    cfg = rita.api.config()
    return cfg if isinstance(cfg, dict) else {}


def prices(cfg):
    try:
        return PriceTable.load(os.path.join(HERE, "prices.toml"), cfg.get("prices_overlay") or None)
    except PriceError as e:
        raise rita.ActionError("price_table", str(e))


def open_meter(cfg):
    path = cfg.get("db_path")
    if not isinstance(path, str) or not path:
        state = rita.api.path("state")
        if not isinstance(state, str) or not state:
            raise rita.ActionError("no_store", "no db_path in config and the core gave no state path")
        os.makedirs(state, exist_ok=True)
        path = os.path.join(state, "meter.sqlite")
    return Meter(SqliteStore(path), prices(cfg))


def pull(meter):
    """Bring the core's meter rows in. Returns the sync summary, or {"error": ...}: callers
    decide what an unreachable core means (for the budget it means over)."""
    try:
        return meter.sync_core(rita.api.call("meter.rows", since_ms=meter.core_since_ms()))
    except Exception as e:
        print(f"meter: could not sync with the core's meter ({type(e).__name__}: {e})", file=sys.stderr)
        return {"error": f"{type(e).__name__}: {e}"}


def bad_args(fn):
    try:
        return fn()
    except (ValueError, TypeError) as e:
        raise rita.ActionError("bad_args", str(e))


@rita.action("ingest")
def ingest(args):
    """args: {"record": {...}} or {"records": [...]}, optional "plugin" and "source"."""
    meter = open_meter(config())
    plugin, source = args.get("plugin"), args.get("source")
    if isinstance(args.get("records"), list):
        results = meter.ingest_many(args["records"], plugin=plugin, source=source)
        return {"results": results, "ingested": sum(1 for r in results if "error" not in r and not r["duplicate"])}
    try:
        return meter.ingest(args.get("record"), plugin=plugin, source=source)
    except BadRecord as e:
        raise rita.ActionError("bad_record", str(e))


@rita.action("heartbeat")
def heartbeat(args):
    return open_meter(config()).heartbeat(args.get("source") or "")


@rita.action("sync")
def sync(args):
    return pull(open_meter(config()))


@rita.action("usage")
def usage(args):
    meter = open_meter(config())
    synced = pull(meter)
    out = bad_args(lambda: meter.usage(args.get("group_by") or ("day",), args.get("since_day"), args.get("until_day")))
    out["core_sync"] = synced
    return out


@rita.action("budget")
def budget(args):
    """Fails closed: any problem reaching config, prices, the ledger or the core's meter answers
    over budget. An argument may lower the configured cap, never raise it."""
    cfg = config()
    cap, asked = cfg.get("budget_usd_per_day"), args.get("budget_usd_per_day")
    numeric = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)  # noqa: E731
    if numeric(asked):
        cap = min(cap, asked) if numeric(cap) else asked
    problem = None
    try:
        meter = open_meter(cfg)
        problem = pull(meter).get("error")
    except Exception as e:
        problem = str(e)
    if problem is not None:
        now = datetime.now(timezone.utc)
        return {
            "over_budget": True, "reason": "ledger_unreadable", "day": now.strftime("%Y-%m-%d"), "now": now.timestamp(),
            "fix": f"the meter could not read its ledger, its price table or the core's meter ({problem}); repair it before spending",
            "budget_usd_per_day": cap if numeric(cap) else None, "spent_usd": None, "remaining_usd": None,
            "calls": None, "unpriced_calls": None, "spend_age_s": None,
        }
    sources = [str(s) for s in cfg.get("required_sources") or []]
    return meter.budget(cap, cfg.get("max_spend_age_s"), list(dict.fromkeys(sources + ["core"])))


@rita.action("rows")
def rows(args):
    limit = args.get("limit", 100)
    limit = limit if isinstance(limit, int) and not isinstance(limit, bool) and 0 < limit <= 5000 else 100
    meter = open_meter(config())
    pull(meter)
    return {"rows": meter.rows(limit=limit)}


@rita.action("prices")
def show_prices(args):
    return prices(config()).describe(today=datetime.now(timezone.utc).date())


@rita.action("reprice")
def reprice(args):
    meter = open_meter(config())
    return bad_args(lambda: meter.reprice(args.get("since_day"), args.get("until_day")))


if __name__ == "__main__":
    rita.run()
