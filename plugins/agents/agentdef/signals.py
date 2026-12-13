"""Neutral input formats for agents, and the deterministic work done on them.

Two formats, both plain JSON with no vendor in them:

- `signals/v1`: what an on-call agent watches. Metrics, errors, log lines and deploys.
- `feedback/v1`: what an improvement advisor reads. Survey answers, support threads, replay and
  funnel summaries.

Vendor exports are converted to these by adapters (see `hotjar_stub.py`).
"""

from __future__ import annotations

import hashlib
import re

SIGNAL_KINDS = ("metric", "error", "log", "deploy")
SEVERITIES = ("info", "warning", "critical")  # least severe first
FEEDBACK_CHANNELS = ("survey", "support", "replay", "funnel")


class FormatError(ValueError):
    pass


def _items(doc, kind: str) -> list:
    if not isinstance(doc, dict) or doc.get("v") != 1 or doc.get("kind") != kind:
        raise FormatError(f'expected {{"v": 1, "kind": "{kind}", ...}}')
    if not isinstance(doc.get("source"), str) or not doc["source"]:
        raise FormatError("source is required")
    items = doc.get("items")
    if not isinstance(items, list):
        raise FormatError("items must be a list")
    return items


def validate_signals(doc) -> dict:
    """Return the document or raise FormatError naming the first bad item."""
    seen = set()
    for i, item in enumerate(_items(doc, "signals")):
        where = f"items[{i}]"
        if not isinstance(item, dict):
            raise FormatError(f"{where} must be an object")
        for key in ("id", "service", "target", "summary", "at"):
            if not isinstance(item.get(key), str) or not item[key]:
                raise FormatError(f"{where}.{key} is required")
        if item["id"] in seen:
            raise FormatError(f"{where}.id {item['id']!r} is repeated")
        seen.add(item["id"])
        if item.get("kind") not in SIGNAL_KINDS:
            raise FormatError(f"{where}.kind must be one of {', '.join(SIGNAL_KINDS)}")
        if item.get("severity") not in SEVERITIES:
            raise FormatError(f"{where}.severity must be one of {', '.join(SEVERITIES)}")
        for key in ("value", "threshold"):
            if key in item and (isinstance(item[key], bool) or not isinstance(item[key], (int, float))):
                raise FormatError(f"{where}.{key} must be a number")
    return doc


def triage(doc) -> list[dict]:
    """Group signals by service and target, worst first. Each group carries the ids of the
    signals behind it (the evidence) and any deploy to the same service in the same window (a
    lead, not a cause). No signal is dropped: `info` groups are listed last."""
    validate_signals(doc)
    groups: dict[tuple[str, str], dict] = {}
    for item in doc["items"]:
        key = (item["service"], item["target"])
        g = groups.setdefault(key, {"service": key[0], "target": key[1], "severity": "info", "evidence": [], "deploys": [], "first_at": item["at"]})
        if item["kind"] == "deploy":
            g["deploys"].append(item["id"])
        else:
            g["evidence"].append(item["id"])
            if SEVERITIES.index(item["severity"]) > SEVERITIES.index(g["severity"]):
                g["severity"] = item["severity"]
        g["first_at"] = min(g["first_at"], item["at"])
    ordered = sorted(groups.values(), key=lambda g: (-SEVERITIES.index(g["severity"]), -len(g["evidence"]), g["service"], g["target"]))
    for g in ordered:
        g["needs_attention"] = g["severity"] != "info" and bool(g["evidence"])
    return ordered


def validate_feedback(doc) -> dict:
    seen = set()
    for i, item in enumerate(_items(doc, "feedback")):
        where = f"items[{i}]"
        if not isinstance(item, dict):
            raise FormatError(f"{where} must be an object")
        for key in ("id", "text", "at"):
            if not isinstance(item.get(key), str) or not item[key]:
                raise FormatError(f"{where}.{key} is required")
        if item["id"] in seen:
            raise FormatError(f"{where}.id {item['id']!r} is repeated")
        seen.add(item["id"])
        if item.get("channel") not in FEEDBACK_CHANNELS:
            raise FormatError(f"{where}.channel must be one of {', '.join(FEEDBACK_CHANNELS)}")
        if "rating" in item and (isinstance(item["rating"], bool) or not isinstance(item["rating"], int) or not 1 <= item["rating"] <= 5):
            raise FormatError(f"{where}.rating must be a whole number from 1 to 5")
        tags = item.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(t, str) and t for t in tags):
            raise FormatError(f"{where}.tags must be a list of strings")
    return doc


_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"(?<![\w.])\+?\d[\d ().-]{7,}\d(?![\w.])")


def _pseudonym(value: str) -> str:
    return "user-" + hashlib.sha256(value.encode()).hexdigest()[:8]


def mask_feedback(doc) -> dict:
    """A stand-in for the core masker, used by the test harness: user identity becomes a stable
    pseudonym and e-mail addresses and phone numbers in free text are replaced. The real masker
    is the `mask` plugin; a headless agent with `masking = "required"` gets it enabled."""
    validate_feedback(doc)
    out = {**doc, "masked": True, "items": []}
    for item in doc["items"]:
        clean = {k: v for k, v in item.items() if k != "user"}
        clean["text"] = _PHONE.sub("[phone]", _EMAIL.sub("[email]", item["text"]))
        user = item.get("user")
        if isinstance(user, dict):
            ident = str(user.get("id") or user.get("email") or "")
            if ident:
                clean["user"] = {"id": _pseudonym(ident)}
        out["items"].append(clean)
    return out


def rank_feedback(doc) -> list[dict]:
    """Ranked improvement candidates from feedback. One candidate per tag; items with no tag are
    grouped by page, then under `untagged`. Score = number of items + number of low ratings
    (1 or 2) + number of distinct channels. Ties break by tag name, so the order is stable.
    Every candidate lists the ids of the items behind it."""
    validate_feedback(doc)
    themes: dict[str, dict] = {}
    for item in doc["items"]:
        keys = item.get("tags") or ([f"page:{item['page']}"] if item.get("page") else ["untagged"])
        for key in keys:
            t = themes.setdefault(key, {"theme": key, "evidence": [], "low_ratings": 0, "channels": set()})
            t["evidence"].append(item["id"])
            t["channels"].add(item["channel"])
            if item.get("rating") in (1, 2):
                t["low_ratings"] += 1
    ranked = []
    for t in themes.values():
        ranked.append({
            "theme": t["theme"],
            "score": len(t["evidence"]) + t["low_ratings"] + len(t["channels"]),
            "evidence": t["evidence"],
            "low_ratings": t["low_ratings"],
            "channels": sorted(t["channels"]),
        })
    ranked.sort(key=lambda r: (-r["score"], r["theme"]))
    for position, r in enumerate(ranked, start=1):
        r["rank"] = position
    return ranked
