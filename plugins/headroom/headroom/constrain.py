"""Headroom as a capacity constraint on another router's decision.

When a router earlier in the chain has already decided (the request carries its decision/v1),
headroom does not route again. It only answers: can the chosen route be served now?

    the route has capacity            -> kept
    it has none, an alternative has   -> moved to the first alternative with capacity,
                                         in the upstream router's own order
    nothing can be shown to have room -> the most conservative allowed route, not admitted,
                                         and the reason says which reading was missing

A route that names no model (prefixes in `not_models`, default `script:`) is kept as it is and
is never a destination. The allowed set is the upstream route and its `alternatives`, nothing else: headroom never
introduces a route the upstream router (and so its policy) did not offer. Kind, owner and the
policy tags pass through untouched.

"Capacity" is the same two separate inputs as everywhere else: the availability latch and the
capacity reading (`admit.admit`). A route no configured pool serves has no reading, and a
missing or stale reading is never headroom.

No I/O: the caller supplies every reading.
"""
from dataclasses import dataclass, field

from . import admit as adm
from . import route as rt

DEFAULT_CONSERVATIVE = ("local", "fast", "balanced", "deep")
DEFAULT_NOT_MODELS = ("script:",)  # route prefixes that name no model: capacity does not apply
KNOWN_FULL = ("exhausted", "over slots", "latched")


@dataclass
class Adjustment:
    route: str  # the alias chosen
    upstream_route: str
    pool: str  # the pool that admitted it; "" when nothing was admitted
    admitted: bool
    adjusted: bool  # the route differs from the upstream router's
    reason: str
    kind: str = ""
    allowed: list = field(default_factory=list)  # upstream route, then its alternatives
    skipped: list = field(default_factory=list)  # [(pool/alias or alias, why)] in the order tried

    # What the decision log reads from any decision.
    model = property(lambda self: self.route)
    pinned = False
    canary = False
    costs = property(lambda self: {})
    warnings = property(lambda self: [])
    earliest_recovery = None
    denied = False


def allowed_routes(upstream):
    """The upstream route, then its alternatives, in order, without repeats."""
    out = []
    for alias in [upstream.get("route")] + list(upstream.get("alternatives") or []):
        if isinstance(alias, str) and alias and alias not in out:
            out.append(alias)
    return out


def serving(cfg, alias, kind):
    """The pools that serve an alias: those listed for the task kind (`default` when the kind is
    not configured). Only when that list does not carry the alias at all, any other kind's."""
    kinds = cfg.get("task_kinds") or {}
    first = kind if kind in kinds else "default"
    for names in ([first], [k for k in kinds if k != first]):
        out = []
        for name in names:
            for raw in kinds.get(name) or []:
                if isinstance(raw, dict) and raw.get("model") == alias and isinstance(raw.get("pool"), str):
                    if raw["pool"] not in out:
                        out.append(raw["pool"])
        if out:
            return out
    return []


def _probe(cfg, alias, kind, pools, admission, availability):
    """(admitting pool or "", [(label, why)]) for one alias."""
    skipped = []
    served = serving(cfg, alias, kind)
    if not served:
        return "", [(alias, "no reading: no configured pool serves this route")]
    for pool in served:
        latch = (availability or {}).get(rt.engine_of(cfg, pool))
        if latch is not None and latch.state == "limited":
            skipped.append((f"{pool}/{alias}", f"latched: limited ({latch.cause})"))
            continue
        cost = ((cfg.get("pools") or {}).get(pool) or {}).get("cost_per_task", {}).get(kind, 0.0)
        ok, why = adm.admit(pools.get(pool), cost, (admission or {}).get(pool))
        if ok:
            return pool, skipped
        skipped.append((f"{pool}/{alias}", why))
    return "", skipped


def _known_full(reasons):
    """True when every pool behind a route answered with a real 'full', not with missing data."""
    return bool(reasons) and all(why.startswith(KNOWN_FULL) for _, why in reasons)


def constrain(upstream, pools, cfg, *, admission, availability):
    """The Adjustment for an upstream decision/v1. Raises ValueError when it names no route."""
    allowed = allowed_routes(upstream if isinstance(upstream, dict) else {})
    if not allowed:
        raise ValueError("the upstream decision names no route")
    first = allowed[0]
    kind = upstream.get("kind") if isinstance(upstream.get("kind"), str) else ""
    prefixes = cfg.get("not_models")
    prefixes = tuple(p for p in prefixes if isinstance(p, str) and p) if isinstance(prefixes, list) else DEFAULT_NOT_MODELS
    if first.startswith(prefixes):
        # Not a model route (a script, say): there is no pool behind it and nothing to constrain.
        return Adjustment(
            route=first, upstream_route=first, pool="", admitted=False, adjusted=False,
            reason=f"kept {first}: not a model route, capacity does not apply", kind=kind, allowed=allowed,
        )
    # A model task is never moved onto a route that is not a model.
    allowed = [a for a in allowed if not a.startswith(prefixes)]
    skipped, by_alias = [], {}
    for alias in allowed:
        pool, why = _probe(cfg, alias, kind, pools, admission, availability)
        by_alias[alias] = why
        skipped.extend(why)
        if pool:
            if alias == first:
                reason = f"kept {first}: {pool} has headroom"
            else:
                reason = f"moved {first} -> {alias}: {_say(by_alias[first])}; {pool} has headroom"
            return Adjustment(
                route=alias, upstream_route=first, pool=pool, admitted=True, adjusted=alias != first,
                reason=reason, kind=kind, allowed=allowed, skipped=skipped,
            )
    # Nothing can be shown to have room. Do not claim any: take the most conservative allowed
    # route that is not known to be full (all of them, when every one is).
    order = cfg.get("conservative")
    order = [a for a in order if isinstance(a, str)] if isinstance(order, list) else list(DEFAULT_CONSERVATIVE)
    open_ = [a for a in allowed if not _known_full(by_alias[a])] or allowed
    choice = min(open_, key=lambda a: (order.index(a) if a in order else len(order), allowed.index(a)))
    reason = f"no capacity shown for {first} ({_say(by_alias[first])})"
    reason += f"; took the most conservative allowed route {choice}, not admitted"
    return Adjustment(
        route=choice, upstream_route=first, pool="", admitted=False, adjusted=choice != first,
        reason=reason, kind=kind, allowed=allowed, skipped=skipped,
    )


def _say(reasons):
    return ", ".join(f"{label}: {why}" for label, why in reasons) or "no reading"


def to_decision_v1(adjustment, upstream, ms=None):
    """The upstream record with the route constrained. Kind, owner, policy and the upstream
    router's extension keys are kept; `upstream` links back to the decision this one adjusts."""
    out = dict(upstream)
    out.update({
        "v": 1,
        "route": adjustment.route,
        "reason": f"headroom: {adjustment.reason}",
        "layer": "headroom",
        "alternatives": [a for a in adjustment.allowed if a != adjustment.route],
        "pool": adjustment.pool,
        "admitted": adjustment.admitted,
        "adjusted": adjustment.adjusted,
        "skipped": [[label, why] for label, why in adjustment.skipped],
        "upstream": {k: upstream[k] for k in ("route", "layer", "reason") if k in upstream},
    })
    if ms is not None:
        out["ms"] = round(ms, 3)
    return out
