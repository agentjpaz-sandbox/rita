"""The router with its inputs wired in, and no wire protocol: everything main.py calls.

Whether a decision is applied is the core's switch (off, shadow, enforce), not this plugin's
business: it always decides, records and returns its route. The one thing it must not do on its
own is spend a canary dispatch, so canaries are claimed only for the kinds listed in
`canary_kinds`; leave that empty unless the switch is `enforce`.
"""
import time
import uuid

from . import constrain as cn
from . import pools as pl
from . import record
from . import route as rt

class ListLog:
    """The fake decision log."""

    def __init__(self):
        self.rows = []

    def append(self, row):
        self.rows.append(row)


class Service:
    def __init__(self, cfg, reader, registry, log, clock=time.time, read_allowance=None, alert=None):
        self.cfg = cfg if isinstance(cfg, dict) else {}
        self.reader = reader
        self.registry = registry
        self.log = log
        self.clock = clock
        self.read_allowance = read_allowance
        self.alert = alert or (lambda message: None)

    def _overrides(self, request_override):
        found = []
        for raw, source in ((self.cfg.get("override"), "profile"), (request_override, "request")):
            if raw is None:
                continue
            try:
                found.append(rt.Override(str(raw["kind"]), str(raw["pool"]), str(raw["model"]), source))
            except (KeyError, TypeError, ValueError) as e:
                self.alert(f"headroom: ignoring a malformed {source} override ({e})")
        return rt.resolve_overrides(found)

    def readings(self, now=None):
        now = self.clock() if now is None else now
        return pl.load_pools(self.cfg.get("pool_sources"), now, self.reader)

    def decide(self, task_kind=None, session="", override=None, task=None, event="prompt", decision_id=None,
               upstream=None):
        """(Decision or None, log row). The decision is None when it failed; a failure is
        recorded and alerted, never raised: a router hint fails open.

        upstream: a decision/v1 from a router earlier in the chain. With one, headroom only
        constrains that decision by capacity (an Adjustment); overrides and canaries do not apply."""
        started = time.perf_counter()
        now = self.clock()
        if isinstance(upstream, dict) and isinstance(upstream.get("kind"), str) and upstream["kind"]:
            task_kind = upstream["kind"]
        requested = task_kind or self.cfg.get("default_kind") or "default"
        task = task if isinstance(task, dict) else {}
        decision, readings, notes, error = None, {}, [], None
        try:
            # Behind another router an empty catalog is not an error: it is "no capacity data",
            # and the constraint answers that like any other missing reading.
            if not (isinstance(upstream, dict) and not self.cfg.get("task_kinds")):
                rt.validate_config(self.cfg)
            chosen, notes = self._overrides(override)
            pools = self.readings(now)
            readings = {
                name: {"reachable": p.reachable, "fresh": p.fresh, "used_frac": round(p.used_frac, 4), "note": p.note}
                for name, p in pools.items()
            }
            availability = self.registry.snapshot(rt.engines(self.cfg), now)
            admission = pl.load_admission(self.cfg.get("pool_sources"), session, self.read_allowance)
            if isinstance(upstream, dict):
                decision = cn.constrain(upstream, pools, self.cfg, admission=admission, availability=availability)
            else:
                # A canary is a real dispatch, so it is claimed only for kinds the profile lists.
                canaries = []
                if requested in (self.cfg.get("canary_kinds") or []):
                    canaries = [e for e, s in availability.items() if s.canary_due and self.registry.claim_canary(e)]
                costs = self.cfg.get("costs")
                decision = rt.route(
                    requested, pools, self.cfg, chosen, admission=admission,
                    costs=costs if isinstance(costs, dict) else None,
                    availability=availability, now=now, canary_engines=canaries,
                )
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            self.alert(f"headroom: decision failed ({error})")
        row = record.log_row(
            decision, ts=now, session=session, event=event,
            decision_id=decision_id or uuid.uuid4().hex[:16], requested_kind=requested,
            sha=record.task_sha(task.get("description"), task.get("prompt")),
            readings=readings, notes=notes, ms=(time.perf_counter() - started) * 1000.0, error=error,
        )
        try:
            self.log.append(row)
        except Exception as e:
            self.alert(f"headroom: could not write the decision log ({type(e).__name__}: {e})")
        return decision, row

    def status(self):
        now = self.clock()
        pools = self.readings(now)
        return {
            "now": now,
            "pools": {
                name: {
                    "kind": p.kind, "reachable": p.reachable, "fresh": p.fresh, "used_frac": p.used_frac,
                    "seconds_to_reset": p.seconds_to_reset, "note": p.note,
                }
                for name, p in pools.items()
            },
            "latches": self.registry.records(now),
        }
