"""Deterministic classification of verified findings. No model call.

Rules, in order:

1. A verdict counts only for an id in its own batch, and only when that id was answered exactly once.
2. No verdict: `unverified`, which stays in the candidate-blocking set.
3. `real` with a proof shorter than MIN_PROOF characters is downgraded to `plausible`.
4. The verifier's `severity`, when valid, replaces the lens's.
5. A non-refuted critical or important finding with no named harm (under MIN_HARM characters)
   becomes a suggestion, with `severity_reason` recorded.
6. `false-positive` at any severity: `rejected`. Kept in the record, out of the blocking set.
   Refutation wins over a duplicate annotation.
7. `duplicate_of` naming another id of the run: `duplicates`.

The result's `blocking` list is the candidate set; precision.gate decides what in it may block.
"""

from __future__ import annotations

from .findings import SEVERITIES

MIN_PROOF = 12
MIN_HARM = 12  # a named harm is a sentence, not a word


def accepted_verdicts(batches: list[tuple[list[str], dict]]) -> dict[str, dict]:
    """id -> verdict. Only an id in its own batch counts, and only when answered exactly once."""
    out: dict[str, dict] = {}
    for ids, result in batches:
        seen: dict[str, list[dict]] = {}
        for v in (result or {}).get("verdicts", []) or []:
            if isinstance(v, dict) and isinstance(v.get("id"), str) and v["id"] in ids:
                seen.setdefault(v["id"], []).append(v)
        out.update({i: vs[0] for i, vs in seen.items() if len(vs) == 1})
    return out


def classify(findings: list[dict], verdicts: dict[str, dict], *, trust_duplicates: bool = True) -> dict[str, list[dict]]:
    """Reject false positives at every severity; retain them in the record."""
    res: dict[str, list[dict]] = {k: [] for k in ("blocking", "rejected", "disputed", "unverified", "duplicates")}
    ids = {f["id"] for f in findings}
    for f in findings:
        v = verdicts.get(f["id"])
        if v is None:
            res["unverified"].append(dict(f, verdict="unverified"))
            res["blocking"].append(dict(f, verdict="unverified"))
            continue
        reason = v.get("reason") if isinstance(v.get("reason"), str) else ""
        g = dict(f, verdict=v["verdict"], verdict_reason=reason, proof=v.get("proof", ""), harm=v.get("harm", ""))
        if g["verdict"] == "real" and len(str(g["proof"]).strip()) < MIN_PROOF:
            # "real" must cite its evidence; a verdict with nothing behind it is an opinion
            g["verdict"] = "plausible"
            g["verdict_reason"] = "downgraded from real: no proof cited. " + reason
        if v.get("severity") in SEVERITIES:
            g["severity"] = v["severity"]
        if v["verdict"] != "false-positive" and g.get("severity") in ("critical", "important") and len(str(v.get("harm") or "").strip()) < MIN_HARM:
            # a true but minor finding (bounded, recoverable) must not hold a merge
            g["severity_reason"] = f"was {g['severity']}: the verifier named no concrete harm"
            g["severity"] = "suggestion"
        dup = v.get("duplicate_of")
        if v["verdict"] == "false-positive":
            res["rejected"].append(g)
        elif trust_duplicates and dup and dup in ids and dup != f["id"]:
            res["duplicates"].append(dict(g, duplicate_of=dup))
        else:
            res["blocking"].append(g)
    return res
