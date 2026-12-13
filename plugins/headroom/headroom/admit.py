"""One admit/deny per candidate pool, from its capacity reading.

Rules, in order:
  unreachable / stale / unreadable -> deny (missing or stale data is never headroom)
  controller-modelled pool         -> ladder.admit; only action "admit" admits
  unmodelled, used + cost >= 0.995 -> deny "exhausted"
  unmodelled, slots set and full   -> deny "over slots N"
  otherwise                        -> admit "headroom"

The availability latch is NOT consulted here: route.py applies it as a separate input.
The ladder is asked not to downgrade or offload: choosing another model is the router's
candidate order, not a second decision inside the ladder.
"""
import math
from dataclasses import dataclass

from . import ladder

EXHAUST_USED = 0.995
EXHAUSTED_BAND_PCT = 99.5
LADDER_DEFAULT_SLOTS = 2


@dataclass(frozen=True)
class PoolAdmission:
    """Admission inputs for one pool. controlled=True: a capacity controller models this pool and
    `allowance` is its latest output (None = no output; the ladder then applies `slots`)."""

    controlled: bool
    slots: int | None
    allowance: dict | None = None
    session_id: str | None = None
    session_class: str | None = None
    in_flight_weight: float = 0.0
    weight: float = 1.0
    operator_limit: int | None = None
    severity_normal: bool = True


def slots_from_source(entry):
    """The `slots` field of a pool_sources entry, or None when absent or invalid."""
    if not isinstance(entry, dict):
        return None
    value = entry.get("slots")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def effective_slots(slots, operator_limit):
    return slots if operator_limit is None else min(slots, operator_limit)


def _capped_allowance(allowance, cap):
    if allowance is None or cap is None:
        return allowance
    levels = allowance.get("levels") or {}
    sessions = levels.get("sessions") or {}
    capped = {
        sid: dict(entry, paid_slots=min(int(entry.get("paid_slots") or 0), cap))
        for sid, entry in sessions.items()
        if isinstance(entry, dict)
    }
    return dict(allowance, levels=dict(levels, sessions=capped))


def _ladder(pool, ctx):
    slots = ctx.slots if ctx.slots is not None else LADDER_DEFAULT_SLOTS
    notes = "" if ctx.slots is not None else f" [slots not configured: default {LADDER_DEFAULT_SLOTS}]"
    used_pct = float(pool.used_frac) * 100.0
    decision = ladder.admit(
        {
            "session_id": ctx.session_id,
            "session_class": ctx.session_class,
            "in_flight_weight": ctx.in_flight_weight,
            "weight": ctx.weight,
            "downgrade_ok": False,
            "offload_ok": False,
        },
        _capped_allowance(ctx.allowance, ctx.operator_limit),
        {
            "max_used_pct": used_pct,
            "band": "exhausted" if used_pct >= EXHAUSTED_BAND_PCT else "normal",
            "severity_normal": ctx.severity_normal,
        },
        None,
        effective_slots(slots, ctx.operator_limit),
    )
    # A missing allowance must be visible in the record, never a silent fallback.
    note = notes + ("" if ctx.allowance is not None else " [no controller allowance: static slots]")
    if decision["action"] == "admit":
        return True, f"ladder admit: {decision['reason']}{note}"
    return False, f"ladder {decision['action']}: {decision['reason']}{note}"


def _why(base, pool):
    note = getattr(pool, "note", "")
    return f"{base}: {note}" if note else base


def admit(pool, cost, ctx):
    """(admitted, reason) for one candidate pool. `pool` is a PoolState, or None for no reading."""
    if pool is None:
        return False, "no reading"
    if not pool.reachable:
        return False, _why("unreachable", pool)
    if not pool.fresh:
        return False, _why("stale", pool)
    figures = (pool.used_frac, cost)
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in figures):
        return False, "unreadable: usage or cost is not a finite number"
    if ctx is not None and ctx.controlled:
        return _ladder(pool, ctx)
    if pool.kind != "self_hosted" and pool.used_frac + cost >= EXHAUST_USED:
        return False, "exhausted"
    if ctx is not None and ctx.slots is not None:
        cap = effective_slots(ctx.slots, ctx.operator_limit)
        if ctx.in_flight_weight + ctx.weight > cap:
            return False, f"over slots {cap}"
    return True, "headroom"
