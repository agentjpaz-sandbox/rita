#!/usr/bin/env python3
"""headroom: the wire side. Events and actions through the SDK; all logic is in `headroom/`.

Config, the availability latches and the decision log reach the core only through `rita.api`.
Pool snapshots are files a deployment's probe writes (their paths are in the profile config).
"""
import os
import sys
import time
from datetime import datetime, timezone

import rita_sdk as rita

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from headroom import availability as av  # noqa: E402
from headroom import constrain as cn  # noqa: E402
from headroom import pools as pl  # noqa: E402
from headroom import record  # noqa: E402
from headroom.service import Service  # noqa: E402


class ApiStore:
    """The registry's store interface over the core's namespaced document store."""

    def get(self, key):
        return rita.api.store_get(key)

    def put(self, key, value):
        rita.api.store_put(key, value)

    def delete(self, key):
        rita.api.call("store.delete", key=key)

    def keys(self, prefix=""):
        return sorted(row["key"] for row in rita.api.store_list(prefix) or [])


class ApiLog:
    def append(self, row):
        rita.api.store_put(f"decision/{int(row['ts'] * 1000):015d}-{row['decision_id']}", row)

    def latest(self, limit):
        rows = rita.api.store_list("decision/") or []
        return [r["value"] for r in sorted(rows, key=lambda r: r["key"])[-limit:]]


def alert(message):
    print(message, file=sys.stderr)


def registry():
    return av.Registry(ApiStore(), warn=alert)


def service():
    return Service(rita.api.config(), pl.FileReader(), registry(), ApiLog(), read_allowance=pl.read_json_file, alert=alert)


def need(args, key):
    value = args.get(key)
    if not isinstance(value, str) or not value:
        raise rita.ActionError("bad_args", f"{key!r} must be a non-empty string")
    return value


@rita.on("prompt")
def on_prompt(event):
    # A decision on the request is a router earlier in the chain: constrain it, do not re-route.
    upstream = event.decision if isinstance(event.decision, dict) and event.decision.get("route") else None
    started = time.perf_counter()
    decision, _ = service().decide(session=event.session, event="prompt", upstream=upstream)
    if decision is None:
        return None
    if upstream is not None:
        return {"route": cn.to_decision_v1(decision, upstream, ms=(time.perf_counter() - started) * 1000.0)}
    v1 = record.to_decision_v1(decision, ms=(time.perf_counter() - started) * 1000.0)
    if v1 is not None:
        return {"route": v1}
    when = ""
    if decision.earliest_recovery:
        when = "; earliest recovery " + datetime.fromtimestamp(decision.earliest_recovery, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return rita.context(f"[headroom] no model pool can take this task now{when}.")


@rita.action("decide")
def decide(args):
    decision, row = service().decide(
        task_kind=args.get("task_kind"), session=str(args.get("session") or ""), override=args.get("override"),
        task=args.get("task"), event=str(args.get("event") or "invoke"), decision_id=args.get("decision_id"),
        upstream=args.get("upstream") if isinstance(args.get("upstream"), dict) else None,
    )
    if decision is None:
        return {"route": None, "record": row}
    if isinstance(decision, cn.Adjustment):
        return {"route": cn.to_decision_v1(decision, args["upstream"]), "record": row}
    return {"route": record.to_decision_v1(decision), "record": row}


@rita.action("status")
def status(args):
    return service().status()


@rita.action("decisions")
def decisions(args):
    limit = args.get("limit", 50)
    limit = limit if isinstance(limit, int) and not isinstance(limit, bool) and 0 < limit <= 1000 else 50
    return {"decisions": ApiLog().latest(limit)}


@rita.action("latch_set")
def latch_set(args):
    try:
        rec = registry().set(
            need(args, "engine"), args.get("state", "limited"), args.get("cause", "outage"),
            str(args.get("source") or "operator"), until=args.get("until"), evidence=args.get("evidence", ""),
        )
    except ValueError as e:
        raise rita.ActionError("bad_args", str(e))
    return {"record": rec}


@rita.action("latch_clear")
def latch_clear(args):
    return {"cleared": registry().clear(need(args, "engine"))}


@rita.action("note_success")
def note_success(args):
    return {"cleared": registry().note_success(need(args, "engine"), canary=args.get("canary") is True)}


@rita.action("note_failure")
def note_failure(args):
    """A dispatcher reports a failed dispatch. A recognised limit signature latches the engine;
    anything else only counts toward a timeout burst."""
    engine = need(args, "engine")
    reg = registry()
    source = str(args.get("source") or "dispatcher")
    signatures = rita.api.config("signatures")
    signatures = signatures.get(engine) if isinstance(signatures, dict) else None
    hit = av.detect(args.get("error_tail"), signatures or [], reg.clock())
    if hit:
        rec = reg.set(engine, "limited", hit["cause"], source, until=hit["until"], evidence=hit["evidence"])
        return {"latched": True, "record": rec}
    rec = reg.note_failure(engine, source)
    return {"latched": rec is not None, "record": rec}


if __name__ == "__main__":
    rita.run()
