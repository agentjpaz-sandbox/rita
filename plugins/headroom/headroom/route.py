"""Pure selection: walk a task kind's ordered candidates; the first one that passes BOTH inputs
wins.

    latch (availability.Status per engine)   limited -> skipped; degraded -> tried last
    capacity reading (PoolState per pool)    admit.admit; no reading -> skipped

Neither input substitutes for the other. An engine with no latch record and no capacity reading
is skipped ("not known to be out" is not room). An engine with room and a live `limited` latch
is skipped too.

Overrides apply by precedence (operator > profile > request). A pin bypasses admission and is
an operator escape hatch, so only `operator` and `profile` may pin; a `request` pin is demoted
to a prefer and the demotion is recorded. A prefer only reorders.

No I/O: the caller supplies every reading. `admission`, `costs` and `availability` are required
keyword arguments so a caller says "none" explicitly instead of by omission.
"""
from dataclasses import dataclass, field

from . import admit as adm

POOL_KINDS = ("subscription", "plan", "api_budget", "self_hosted")
OVERRIDE_KINDS = ("prefer", "pin")
OVERRIDE_SOURCES = ("operator", "profile", "request")  # precedence, highest first
PIN_SOURCES = ("operator", "profile")


@dataclass(frozen=True)
class PoolState:
    name: str
    kind: str
    used_frac: float
    elapsed_frac: float
    seconds_to_reset: float
    burn_per_h: float
    fresh: bool
    reachable: bool
    note: str = ""

    def __post_init__(self):
        if self.kind not in POOL_KINDS:
            raise ValueError(f"unknown pool kind: {self.kind}")


@dataclass(frozen=True)
class Candidate:
    pool: str
    model: str
    min_capability: str = ""
    context_profile: str = "default"

    @property
    def label(self):
        return f"{self.pool}/{self.model}"


@dataclass(frozen=True)
class Override:
    kind: str
    pool: str
    model: str
    source: str

    def __post_init__(self):
        if self.kind not in OVERRIDE_KINDS:
            raise ValueError(f"unknown override kind: {self.kind}")
        if self.source not in OVERRIDE_SOURCES:
            raise ValueError(f"unknown override source: {self.source}")


@dataclass
class Decision:
    pool: str
    model: str
    context_profile: str
    reason: str
    pinned: bool
    kind: str = ""
    admitted: bool = False  # True only when a candidate passed both inputs
    canary: bool = False  # this dispatch is the half-open canary of a limited engine
    skipped: list = field(default_factory=list)  # [(label, why)] in the order tried
    costs: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    earliest_recovery: float | None = None  # set on a deny, when any skipped engine names a time

    @property
    def denied(self):
        return not self.pool


def validate_config(cfg):
    """Raise ValueError naming the first problem. An empty catalog is an error, not 'route nothing'."""
    if not isinstance(cfg, dict):
        raise ValueError("config must be an object")
    kinds = cfg.get("task_kinds")
    if not isinstance(kinds, dict) or not kinds:
        raise ValueError("task_kinds is empty: the router has no candidates to choose from")
    pools = cfg.get("pools", {})
    if not isinstance(pools, dict):
        raise ValueError("pools must be an object")
    for name, entry in pools.items():
        if not isinstance(entry, dict) or entry.get("kind") not in POOL_KINDS:
            raise ValueError(f"pools.{name}: kind must be one of {', '.join(POOL_KINDS)}")
        for task, value in (entry.get("cost_per_task") or {}).items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise ValueError(f"pools.{name}.cost_per_task.{task}: must be a non-negative number")
    for kind, raw in kinds.items():
        if not isinstance(raw, list) or not raw:
            raise ValueError(f"task_kinds.{kind}: needs at least one candidate")
        for c in raw:
            _candidate(c, f"task_kinds.{kind}")
    last = cfg.get("last_resort", {})
    if not isinstance(last, dict):
        raise ValueError("last_resort must be an object")
    for kind, entry in last.items():
        if entry != "deny":
            _candidate(entry, f"last_resort.{kind}")
    return cfg


def _candidate(raw, where):
    if not isinstance(raw, dict) or not isinstance(raw.get("pool"), str) or not isinstance(raw.get("model"), str):
        raise ValueError(f"{where}: a candidate needs string pool and model")
    if not raw["pool"] or not raw["model"]:
        raise ValueError(f"{where}: pool and model must not be empty")
    return Candidate(
        pool=raw["pool"],
        model=raw["model"],
        min_capability=str(raw.get("min_capability", "")),
        context_profile=str(raw.get("context_profile", "default")),
    )


def resolve_overrides(overrides):
    """The winning override and the notes about any that were demoted or lost.

    overrides: iterable of Override (None entries ignored). Highest-precedence source wins."""
    notes = []
    chosen = None
    present = sorted((o for o in overrides or [] if o is not None), key=lambda o: OVERRIDE_SOURCES.index(o.source))
    for o in present:
        if o.kind == "pin" and o.source not in PIN_SOURCES:
            notes.append(f"pin from {o.source} demoted to prefer: only {' and '.join(PIN_SOURCES)} may pin")
            o = Override("prefer", o.pool, o.model, o.source)
        if chosen is None:
            chosen = o
    return chosen, notes


def engine_of(cfg, pool):
    """The availability engine id behind a pool: pools.<pool>.engine, else the pool name."""
    entry = (cfg.get("pools") or {}).get(pool)
    engine = entry.get("engine") if isinstance(entry, dict) else None
    return engine if isinstance(engine, str) and engine else pool


def engines(cfg):
    out = []
    for raw in (cfg.get("task_kinds") or {}).values():
        for c in raw:
            e = engine_of(cfg, c["pool"])
            if e not in out:
                out.append(e)
    return out


def _order_by_cost(candidates, costs, preferred):
    """Stable sort by cost, only within one min_capability group: a cheaper lower tier never
    jumps a higher one. A preferred candidate stays in front. Unpriced candidates sort last in
    their group."""
    tiers = []
    for c in candidates:
        if c.min_capability not in tiers:
            tiers.append(c.min_capability)
    candidates.sort(
        key=lambda c: (c is not preferred, tiers.index(c.min_capability), costs.get(c.label, float("inf")))
    )


def route(task_kind, pools, cfg, override, *, admission, costs, availability, now=None, canary_engines=()):
    """Choose a candidate for `task_kind`.

    pools: {pool name: PoolState}; a pool absent from it has no reading and is skipped.
    admission: {pool name: PoolAdmission} or None.
    costs: {"pool/model": relative cost} or None (config order).
    availability: {engine id: availability.Status} or None (no registry wired). An engine absent
        from it has no latch, which is "not known to be out" and nothing more.
    canary_engines: limited engines whose canary slot the caller has already claimed.
    """
    task_kinds = cfg.get("task_kinds") or {}
    if task_kind in task_kinds:
        kind = task_kind
    elif "default" in task_kinds:
        kind = "default"
    else:
        raise ValueError(f"unknown task kind: {task_kind!r}, and no 'default' kind is configured")
    candidates = [_candidate(raw, f"task_kinds.{kind}") for raw in task_kinds[kind]]
    if not candidates:
        raise ValueError(f"task_kinds.{kind}: needs at least one candidate")
    availability = availability or {}
    warnings = []

    def latch(pool_name):
        return availability.get(engine_of(cfg, pool_name))

    for c in candidates:
        s = latch(c.pool)
        if s is not None and s.warning and s.warning not in warnings:
            warnings.append(s.warning)

    if override is not None and override.kind == "pin":
        if override.source not in PIN_SOURCES:
            raise ValueError("a request may not pin; pass overrides through resolve_overrides")
        profile = next((c.context_profile for c in candidates if (c.pool, c.model) == (override.pool, override.model)), "default")
        # The pin bypasses admission, but the record still says what the inputs were.
        state, s = pools.get(override.pool), latch(override.pool)
        ok, why = adm.admit(state, 0.0, (admission or {}).get(override.pool))
        if not ok:
            warnings.append(f"pinned pool would not be admitted: {why}")
        if s is not None and s.state != "up":
            warnings.append(f"pinned engine is latched {s.state} ({s.cause})")
        return Decision(
            pool=override.pool, model=override.model, context_profile=profile,
            reason=f"pin:{override.source}", pinned=True, kind=kind, admitted=False, warnings=warnings,
        )

    preferred = None
    if override is not None:
        preferred = next((c for c in candidates if (c.pool, c.model) == (override.pool, override.model)), None)
        if preferred is not None:
            candidates.remove(preferred)
            candidates.insert(0, preferred)
    if costs is not None:
        _order_by_cost(candidates, costs, preferred)
    # Degraded engines stay eligible but are tried after every other candidate.
    candidates.sort(key=lambda c: getattr(latch(c.pool), "state", "up") == "degraded")

    skipped = []
    recoveries = []
    for c in candidates:
        s = latch(c.pool)
        canary = False
        if s is not None and s.state == "limited":
            if engine_of(cfg, c.pool) in canary_engines:
                canary = True
            else:
                until = f" until {s.until:.0f}" if s.until else ""
                due = "; canary due" if s.canary_due else ""
                skipped.append((c.label, f"latched: limited{until} ({s.cause}){due}"))
                if s.until:
                    recoveries.append(s.until)
                continue
        state = pools.get(c.pool)
        cost = ((cfg.get("pools") or {}).get(c.pool) or {}).get("cost_per_task", {}).get(kind, 0.0)
        ok, why = adm.admit(state, cost, (admission or {}).get(c.pool))
        if not ok:
            skipped.append((c.label, why))
            if state is not None and why == "exhausted" and now is not None and state.seconds_to_reset > 0:
                recoveries.append(now + state.seconds_to_reset)
            continue
        reason = "admit"
        if c is preferred:
            reason += f" prefer:{override.source}"
        if canary:
            reason += " canary"
        if s is not None and s.state == "degraded":
            reason += f" degraded:{s.cause}"
        return Decision(
            pool=c.pool, model=c.model, context_profile=c.context_profile, reason=reason,
            pinned=False, kind=kind, admitted=True, canary=canary, skipped=skipped,
            costs=dict(costs or {}), warnings=warnings,
        )

    entry = (cfg.get("last_resort") or {}).get(kind)
    if isinstance(entry, dict):
        # An explicit operator fallback. It is not an admission and the record says so.
        last = _candidate(entry, f"last_resort.{kind}")
        return Decision(
            pool=last.pool, model=last.model, context_profile=last.context_profile,
            reason="last_resort: every candidate skipped", pinned=False, kind=kind, admitted=False,
            skipped=skipped, costs=dict(costs or {}), warnings=warnings,
        )
    return Decision(
        pool="", model="", context_profile="", reason="deny: every candidate skipped", pinned=False,
        kind=kind, admitted=False, skipped=skipped, costs=dict(costs or {}), warnings=warnings,
        earliest_recovery=min(recoveries) if recoveries else None,
    )
