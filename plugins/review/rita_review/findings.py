"""The finding format (schema/review-finding.v1.schema.json), checked by hand: stdlib has no JSON Schema.

A lens returns {"findings": [...], "coverage": "..."}. The runner assigns `id` and `lens`; the
model supplies the rest. A finding that fails the format is kept under `invalid_findings` with the
reason, never dropped.
"""

from __future__ import annotations

from typing import Any

SEVERITIES = ("critical", "important", "suggestion", "nit")
VERIFICATIONS = ("VERIFIED", "UNVERIFIED", "needs-live-evidence")
VERDICTS = ("real", "plausible", "false-positive")
RISKS = ("low", "medium", "high")
_REQUIRED_TEXT = ("file", "claim", "evidence")
_OPTIONAL_TEXT = ("unverified_reason", "quote", "counterexample")


def finding_problems(finding: Any, *, diff_review: bool = True) -> list[str]:
    """Why a model-supplied finding is malformed; [] when it is well formed."""
    if not isinstance(finding, dict):
        return ["finding is not an object"]
    out = []
    if finding.get("severity") not in SEVERITIES:
        out.append(f"severity must be one of {list(SEVERITIES)}")
    for key in _REQUIRED_TEXT:
        if not isinstance(finding.get(key), str) or not finding[key].strip():
            out.append(f"{key} must be a non-empty string")
    file = finding.get("file")
    if isinstance(file, str) and (file.startswith("/") or ".." in file.split("/")):
        out.append("file must be a repo-relative path")
    if type(finding.get("line")) is not int or finding["line"] < 0:
        out.append("line must be an integer >= 0 (0 for a finding about the whole file)")
    if finding.get("verification") not in VERIFICATIONS:
        out.append(f"verification must be one of {list(VERIFICATIONS)}")
    for key in _OPTIONAL_TEXT:
        if key in finding and not isinstance(finding[key], str):
            out.append(f"{key} must be a string")
    if diff_review and not str(finding.get("counterexample") or "").strip():
        out.append("counterexample is required for a diff review")
    return out


def split_lens_output(output: Any, lens: str, *, start: int = 1) -> tuple[list[dict], list[dict], str, list[str]]:
    """-> (findings with id and lens assigned, invalid findings with `problems`, coverage, problems of the envelope)."""
    if not isinstance(output, dict):
        return [], [], "", ["lens output is not an object"]
    problems = []
    raw = output.get("findings")
    if not isinstance(raw, list):
        return [], [], "", ["`findings` must be a list"]
    coverage = output.get("coverage")
    if not isinstance(coverage, str) or not coverage.strip():
        # An empty findings list means something only next to a statement of what was checked.
        problems.append("`coverage` must say what the lens checked")
        coverage = ""
    good, bad = [], []
    n = start
    for item in raw:
        issues = finding_problems(item)
        if issues:
            bad.append({"lens": lens, "finding": item, "problems": issues})
            continue
        # Model-supplied `id` and `lens` are overwritten: identity belongs to the runner.
        good.append({**item, "id": f"{lens}-{n}", "lens": lens})
        n += 1
    return good, bad, coverage, problems


VERIFY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "verdict": {"type": "string", "enum": list(VERDICTS)},
                    "severity_fair": {"type": "boolean"},
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "condition": {"type": "string"},
                    "harm": {
                        "type": "string",
                        "description": "The concrete harm the defect causes: what is lost, corrupted, exposed, served wrong or taken down, how much, and whether it is recoverable. Empty when the effect is bounded, recoverable or already contained.",
                    },
                    "duplicate_of": {"type": "string"},
                    "reason": {"type": "string"},
                    "proof": {
                        "type": "string",
                        "description": "For `real`: the quoted line that decides it and the concrete input, path or test that fails. Empty for the other verdicts.",
                    },
                },
                "required": ["id", "verdict", "severity_fair", "reason", "proof", "harm"],
            },
        },
        "coverage": {"type": "string"},
    },
    "required": ["verdicts", "coverage"],
}


def verifier_output_problems(output: Any) -> list[str]:
    if not isinstance(output, dict) or not isinstance(output.get("verdicts"), list):
        return ["verifier output has no `verdicts` list"]
    out = []
    for i, v in enumerate(output["verdicts"]):
        if not isinstance(v, dict) or not isinstance(v.get("id"), str) or v.get("verdict") not in VERDICTS:
            out.append(f"verdicts[{i}] has no id or no verdict in {list(VERDICTS)}")
    return out


def synth_schema(followup_ids: list[str]) -> dict[str, Any]:
    """The synthesizer's output schema. `followups[].lens` is an enum of registered ids: the ids
    come from the registry, never from the model."""
    return {
        "type": "object",
        "properties": {
            "combinations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "hypothesis": {"type": "string"},
                        "findings": {"type": "array", "items": {"type": "string"}},
                        "scenario": {"type": "string"},
                        "severity_estimate": {"type": "string", "enum": ["critical", "important", "suggestion"]},
                    },
                    "required": ["hypothesis", "findings", "scenario", "severity_estimate"],
                },
            },
            "gaps": {
                "type": "array",
                "items": {"type": "object", "properties": {"area": {"type": "string"}, "why": {"type": "string"}}, "required": ["area", "why"]},
            },
            "followups": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "lens": {"type": "string", "enum": list(followup_ids)},
                        "scenario": {"type": "string"},
                        "files": {"type": "array", "items": {"type": "string"}},
                        "question": {"type": "string"},
                    },
                    "required": ["lens", "scenario", "files", "question"],
                },
            },
            "residual_risk": {"type": "string", "enum": list(RISKS)},
            "stop": {"type": "boolean"},
            "rationale": {"type": "string"},
        },
        "required": ["combinations", "gaps", "followups", "residual_risk", "stop", "rationale"],
    }


def synth_output_problems(output: Any) -> list[str]:
    if not isinstance(output, dict):
        return ["synthesizer output is not an object"]
    out = []
    for key in ("combinations", "gaps", "followups"):
        if not isinstance(output.get(key), list):
            out.append(f"`{key}` must be a list")
    if output.get("residual_risk") not in RISKS:
        out.append(f"`residual_risk` must be one of {list(RISKS)}")
    if not isinstance(output.get("stop"), bool):
        out.append("`stop` must be true or false")
    return out
