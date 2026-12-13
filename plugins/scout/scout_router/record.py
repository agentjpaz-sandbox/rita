"""A decision as a decision/v1 record, and the context line the adapter injects."""
from __future__ import annotations

from . import policy, specialists

# Fields the schema names; everything else in the record is an extension the schema allows.
V1_FIELDS = ("v", "route", "kind", "owner", "reason", "confidence", "layer", "alternatives", "policy", "ms")


def to_record(decision: dict, task: str, cfg) -> dict:
    """decision/v1: `v` 1, `route`, `kind`, `owner` (omitted when no specialist fits), `reason`
    prefixed with the layer, `confidence`, `layer`, `alternatives` (other routes, best first, as
    strings), `policy` (tags), `ms`. Extensions: `classes`, `scores`, `parallel`, `strategy`, `errors`."""
    kind = cfg.class_kind.get(decision["classes"][0], cfg.class_kind.get("general", "answer"))
    reason = decision["reason"]
    if not reason.startswith(decision["layer"] + ":"):
        reason = f"{decision['layer']}: {reason}"
    rec = {
        "v": 1,
        "route": decision["route"],
        "kind": kind,
        "reason": reason,
        "confidence": float(decision["confidence"]),
        "layer": decision["layer"],
        "alternatives": [a["route"] for a in decision["alternatives"] if a["route"] != decision["route"]],
        "policy": policy.policy_tags(task, cfg),
        "ms": float(decision.get("ms", 0.0)),
        "classes": list(decision["classes"]),
        "strategy": decision["strategy"],
    }
    who = specialists.owner(task, kind, cfg)
    if who:
        rec["owner"] = who
    if decision["alternatives"]:
        rec["scores"] = {a["route"]: a["score"] for a in decision["alternatives"]}
    if decision.get("parallel"):
        # Sub-task text is the operator's prompt; the record carries routes only.
        rec["parallel"] = [p["route"] for p in decision["parallel"]]
    if decision.get("errors"):
        rec["errors"] = list(decision["errors"])
    return rec


def context(rec: dict) -> str:
    """The hint as the agent sees it. Without this text a decision changes nothing."""
    head = f"[scout] route={rec['route']} kind={rec.get('kind', '')}"
    if rec.get("owner"):
        head += f" owner={rec['owner']}"
    lines = [head + f" ({rec['reason']}; confidence {rec['confidence']:.2f})"]
    if rec.get("parallel"):
        lines.append(f"[scout] the task lists {len(rec['parallel'])} independent items: {', '.join(rec['parallel'])}")
    if rec.get("policy"):
        lines.append("[scout] policy: " + ", ".join(rec["policy"]) + ". Do not attempt it; offer the safe path instead.")
    return "\n".join(lines)
