"""The positive allow-list scrub.

Only fields named here, with a value of the stated shape, leave a session. Everything else is
dropped and counted by name: an unknown field is never copied, whatever it holds. Free text
(a lesson) is on the list only when the residual leak audit finds nothing in it.
"""
import re

import rita_mask   # the SDK's masking library: the one pattern table, shared with the built-in mask guard


def leaks(text):
    """The residual leak audit at the strict level: secrets and personal data, plus host names, IP
    addresses, home paths and long key-like runs. Kinds only, never values."""
    return rita_mask.leaks(text, strict=True)

OUTCOMES = ("merged", "pr-opened", "abandoned", "blocked", "done", "error")

_ID = re.compile(r"^[a-z0-9][a-z0-9_:-]{0,63}$")          # no dots, slashes or '@': not a host, path or address
_HEX = re.compile(r"^[0-9a-f]{8,64}$")
_FP = re.compile(r"^[0-9a-f]{16}$")

def _ident(v):
    return v if isinstance(v, str) and _ID.match(v) else None


def _count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 10**9 else None


def _number(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 10**9 else None


def _counts_by_id(v):
    """A map of identifier to count. Entries whose key is not a plain identifier are dropped."""
    if not isinstance(v, dict):
        return None
    return {k: n for k, n in v.items() if _ident(k) and _count(n) is not None}


def _fingerprints(v):
    if not isinstance(v, list):
        return None
    return [f for f in v if isinstance(f, str) and _FP.match(f)][:200]


def _text(v):
    if not isinstance(v, str) or not v.strip() or len(v) > 500 or leaks(v):
        return None
    return v.strip()


ALLOW = {
    "session_outcome/v1": {
        "session": lambda v: v if isinstance(v, str) and _HEX.match(v) else None,
        "profile": _ident,
        "route": _ident,
        "outcome": lambda v: v if v in OUTCOMES else None,
        "usd": _number,
        "seconds": _number,
        "prompts": _count,
        "tool_calls": _count,
        "questions_asked": _count,
        "corrections": _count,
        "interruptions": _count,
        "denies": _counts_by_id,
        "grants": _counts_by_id,
        "errors": _counts_by_id,
        "prompt_fingerprints": _fingerprints,
    },
    "lesson/v1": {
        "source": lambda v: v if isinstance(v, str) and re.match(r"^(?:run|session|operator):[0-9a-f]{8,64}$|^operator$", v) else None,
        "text": _text,
        "scope": lambda v: v if v in ("shared", "org") else None,
        "profile": _ident,
    },
    "feedback/v1": {
        "target": lambda v: v if isinstance(v, str) and re.match(r"^(?:run|survey):[0-9a-f]{8,64}$", v) else None,
        "rating": lambda v: v if isinstance(v, int) and not isinstance(v, bool) and -5 <= v <= 5 else None,
        "note": _text,
    },
}
REQUIRED = {"session_outcome/v1": ("session", "outcome"), "lesson/v1": ("text",), "feedback/v1": ("target", "rating")}


def scrub(record):
    """(clean record or None, report). The clean record holds allow-listed fields only.

    report = {"schema", "dropped": [field names], "refused": reason or None}. Field names of
    dropped fields are reported only when the name itself is a plain identifier.
    """
    schema = record.get("schema") if isinstance(record, dict) else None
    report = {"schema": schema if schema in ALLOW else None, "dropped": [], "refused": None}
    if schema not in ALLOW:
        report["refused"] = "unknown_schema"
        return None, report
    clean = {"schema": schema}
    for field, value in record.items():
        if field == "schema":
            continue
        check = ALLOW[schema].get(field)
        kept = check(value) if check else None
        if kept is None:
            report["dropped"].append(field if _ident(field) else "<unnamed>")
            continue
        if isinstance(value, dict) and len(kept) != len(value):
            report["dropped"].append(f"{field}.*")
        clean[field] = kept
    missing = [f for f in REQUIRED[schema] if f not in clean]
    if missing:
        leaked = schema != "session_outcome/v1" and any(
            isinstance(record.get(f), str) and leaks(record[f]) for f in missing)
        report["refused"] = "leak" if leaked else "missing:" + ",".join(missing)
        return None, report
    report["dropped"].sort()
    return clean, report
