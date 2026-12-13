"""Decision -> decision/v1 (the wire record) and -> the shadow log row."""
import hashlib

LAYER = "headroom"


def task_sha(description, prompt):
    """A stable digest of a task's text, so the same task seen twice can be recognised without
    storing prompts. None when there is no text."""
    if not isinstance(description, str) and not isinstance(prompt, str):
        return None
    text = (description if isinstance(description, str) else "") + "\x00" + (prompt if isinstance(prompt, str) else "")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def to_decision_v1(decision, ms=None):
    """The decision/v1 record, or None when nothing was chosen (`route` may not be empty).

    `route` is the candidate's model alias. `confidence` is left out: admission is deterministic
    and the source has no such figure. Everything else headroom-specific rides as extension keys."""
    if decision.denied:
        return None
    out = {
        "v": 1,
        "route": decision.model,
        "kind": decision.kind,
        "reason": f"{LAYER}: {decision.reason}",
        "layer": LAYER,
        "alternatives": _unique(label.split("/", 1)[1] for label, _ in decision.skipped if "/" in label),
        "pool": decision.pool,
        "pinned": decision.pinned,
        "admitted": decision.admitted,
        "skipped": [[label, why] for label, why in decision.skipped],
    }
    if decision.canary:
        out["canary"] = True
    if decision.warnings:
        out["warnings"] = list(decision.warnings)
    if ms is not None:
        out["ms"] = round(ms, 3)
    return out


def _unique(items):
    out = []
    for item in items:
        if item and item not in out:
            out.append(item)
    return out


def log_row(decision, *, ts, session, event, decision_id, requested_kind, sha, readings, notes, ms, error=None):
    """One row of the decision log. Never holds task text."""
    return {
        "ts": ts,
        "session": session,
        "event": event,
        "decision_id": decision_id,
        "task_sha": sha,
        "requested_kind": requested_kind,
        "kind": decision.kind if decision else None,
        "pool": decision.pool if decision else None,
        "model": decision.model if decision else None,
        "reason": decision.reason if decision else None,
        "pinned": decision.pinned if decision else None,
        "admitted": decision.admitted if decision else None,
        "canary": decision.canary if decision else None,
        "skipped": [[label, why] for label, why in decision.skipped] if decision else [],
        "costs": decision.costs if decision else {},
        "warnings": (list(decision.warnings) if decision else []) + list(notes or []),
        "earliest_recovery": decision.earliest_recovery if decision else None,
        "upstream_route": getattr(decision, "upstream_route", None),
        "adjusted": getattr(decision, "adjusted", None),
        "readings": readings,
        "ms": round(ms, 3),
        "error": error,
    }
