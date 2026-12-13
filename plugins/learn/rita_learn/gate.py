"""The eval gate. A proposal is recorded only when the scenarios say the change does no harm.

`scorer(candidate_or_None)` returns `{"total": float, "scenarios": {id: {"score": float,
"passed": bool, "gate": bool}}}`: called with None for the baseline and with the candidate for
the trial. The scorer evaluates the change in its own sandbox; this module never applies one.

Keep rule: no gate scenario fails with the change, and after >= before exactly (no tolerance).
A replay, where one exists, must add no new failure. Every decision goes on the timeline; only
a kept (or operator-forced) candidate becomes a proposal.
"""
from . import allowlist


def _failed_gates(result):
    return sorted(s for s, r in result.get("scenarios", {}).items() if r.get("gate") and not r.get("passed"))


def evaluate(candidate, scorer, baseline=None, replay=None):
    """One decision record for one candidate. Does not write anything."""
    decision = {"schema": "learn.decision/v1", "candidate": candidate["id"], "kind": candidate.get("kind"),
                "before": None, "after": None, "deltas": {}, "gate_scenarios_failed": [],
                "replay": "not_available", "verdict": "rejected", "reason": ""}
    try:
        decision["applies"] = allowlist.check(candidate)
    except allowlist.NotAllowed as e:
        decision["reason"] = f"not-allowlisted: {e}"       # never tested
        return decision
    before = baseline if baseline is not None else scorer(None)
    after = scorer(candidate)
    decision["before"], decision["after"] = before["total"], after["total"]
    decision["deltas"] = {
        s: round(r["score"] - before.get("scenarios", {}).get(s, {}).get("score", 0.0), 6)
        for s, r in sorted(after.get("scenarios", {}).items())
        if r["score"] != before.get("scenarios", {}).get(s, {}).get("score")}
    decision["gate_scenarios_failed"] = _failed_gates(after)
    if decision["gate_scenarios_failed"]:
        decision["reason"] = "a gate scenario fails with the change"
        return decision
    if after["total"] < before["total"]:
        decision["reason"] = "the score is lower with the change"
        return decision
    if replay is not None:
        runs, new_failures = replay(candidate)
        decision["replay"] = {"runs": runs, "new_failures": new_failures}
        if new_failures > 0:
            decision["reason"] = "the replay shows a new failure"
            return decision
    decision["verdict"] = "kept"
    return decision


def proposal_from(candidate, decision, created):
    return {"schema": "proposal/v1", "id": candidate["id"], "created": created, "status": "accepted",
            "candidate": candidate, "decision": decision}


def run(store, candidates, scorer, created, replay=None):
    """Gate every candidate; write decisions and, for the kept ones, proposals. Returns the decisions."""
    known = {p["id"] for p in store.proposals()} | {d["candidate"] for d in store.decisions()}
    baseline, decisions = None, []
    for cand in candidates:
        if cand["id"] in known:
            continue
        try:
            allowlist.check(cand)
            baseline = baseline if baseline is not None else scorer(None)
        except allowlist.NotAllowed:
            pass
        decision = evaluate(cand, scorer, baseline=baseline, replay=replay)
        decision["at"] = created
        store.add_decision(decision)
        if decision["verdict"] == "kept":
            store.write_proposal(proposal_from(cand, decision, created))
        decisions.append(decision)
    return decisions


def force(store, candidate, operator, reason, created):
    """An operator keeps a change the gate rejected. Still allow-listed; recorded as forced."""
    if not operator or not reason:
        raise ValueError("a forced change needs an operator and a reason")
    allowlist.check(candidate)
    decision = {"schema": "learn.decision/v1", "candidate": candidate["id"], "kind": candidate["kind"],
                "verdict": "forced", "operator": operator, "reason": reason, "at": created}
    store.add_decision(decision)
    store.write_proposal(proposal_from(candidate, decision, created))
    return decision
