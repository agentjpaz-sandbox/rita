"""What a candidate may touch. A positive list, checked before any scenario runs.

Config kinds carry `change = {dotted.path: value}`; every path must match the kind's patterns.
File kinds (`pr_only`) carry `change = {"files": [...], "text": ...}`; every file must sit under
the kind's directory. Policy, guardrails, masking, budgets, profiles, required plugins, targets
and organisation modules are on no list, so no candidate can name them.
"""
import re

KINDS = {
    "routing_rule": {"applies": "auto_after_gate", "paths": [r"routing\.rules\.[a-z0-9_-]+(\.[a-z0-9_-]+)*", r"routing\.default"]},
    "route_stats": {"applies": "auto_after_gate", "paths": [r"routing\.proven\.[a-z0-9_-]+(\.[a-z0-9_-]+)*"]},
    "router_model": {"applies": "auto_after_gate", "paths": [r"routers\.[a-z0-9_-]+\.model\.current"]},
    "lesson": {"applies": "auto_after_gate", "paths": [r"lessons\.[a-z0-9_-]+\.(status|text)"]},
    "skill_text": {"applies": "pr_only", "dirs": ["skills/"]},
    "scenario": {"applies": "pr_only", "dirs": ["scenarios/"]},
    "script": {"applies": "pr_only", "dirs": ["tools/"]},
}
_FILE = re.compile(r"^[a-z0-9][a-z0-9_./-]*$")


class NotAllowed(Exception):
    pass


def check(candidate):
    """Raise NotAllowed unless every field or file the candidate touches is allow-listed."""
    kind = candidate.get("kind")
    spec = KINDS.get(kind)
    if spec is None:
        raise NotAllowed(f"unknown kind {kind!r}")
    change = candidate.get("change")
    if not isinstance(change, dict) or not change:
        raise NotAllowed("empty change")
    if "paths" in spec:
        for path in change:
            if not any(re.fullmatch(p, path) for p in spec["paths"]):
                raise NotAllowed(f"field {path!r} is not on the allow-list for {kind}")
    else:
        if set(change) - {"files", "text"}:
            raise NotAllowed(f"{kind} changes carry only files and text")
        files = change.get("files")
        if not isinstance(files, list) or not files:
            raise NotAllowed("no files named")
        for f in files:
            if not (isinstance(f, str) and _FILE.match(f) and ".." not in f
                    and any(f.startswith(d) for d in spec["dirs"])):
                raise NotAllowed(f"file {f!r} is outside {', '.join(spec['dirs'])}")
    return spec["applies"]
