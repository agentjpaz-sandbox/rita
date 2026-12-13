"""STUB. A Hotjar-style adapter: converts a survey-and-feedback export into `feedback/v1`.

This is a stub in two senses, and both matter:

1. It never talks to a network. `fetch()` raises. A real adapter is a `skill` plugin with a
   credential handle and read-only tools.
2. The input field names below are illustrative. They were written from the general shape of a
   survey export (a list of responses, each with an id, a page, a free-text answer, a score and a
   timestamp), not checked against the vendor's export format or API. Do not point it at a real
   export and trust the result.

What is real: the output is validated `feedback/v1`, so everything downstream of the adapter
(masking, ranking, the advisor's scenario) is exercised with realistic input.
"""

from __future__ import annotations

from .signals import FormatError, validate_feedback

STUB = True


def fetch(*_args, **_kwargs):
    raise NotImplementedError("hotjar_stub is a stub: it has no network access and no credential handling")


def to_neutral(export: dict) -> dict:
    """Illustrative export shape:
    {"site": "...", "exported_at": "...", "responses": [
        {"response_id": "...", "page_url": "/checkout", "answer": "...", "score": 0-10 or null,
         "kind": "survey" | "feedback_widget" | "recording_note", "created": "...",
         "labels": ["..."], "respondent": {"id": "...", "email": "..."}}]}
    """
    if not isinstance(export, dict) or not isinstance(export.get("responses"), list):
        raise FormatError("expected an object with a `responses` list")
    channel_of = {"survey": "survey", "feedback_widget": "survey", "recording_note": "replay"}
    items = []
    for i, r in enumerate(export["responses"]):
        if not isinstance(r, dict):
            raise FormatError(f"responses[{i}] must be an object")
        if r.get("kind") not in channel_of:
            raise FormatError(f"responses[{i}].kind is not one this stub maps")
        item = {
            "id": f"hj-{r.get('response_id')}",
            "channel": channel_of[r["kind"]],
            "text": r.get("answer") or "",
            "at": r.get("created") or "",
            "tags": list(r.get("labels") or []),
        }
        if r.get("page_url"):
            item["page"] = r["page_url"]
        score = r.get("score")
        if isinstance(score, int) and not isinstance(score, bool) and 0 <= score <= 10:
            # 0..10 onto 1..5: 0-1 -> 1, 2-3 -> 2, 4-6 -> 3, 7-8 -> 4, 9-10 -> 5
            item["rating"] = 1 if score <= 1 else 2 if score <= 3 else 3 if score <= 6 else 4 if score <= 8 else 5
        if isinstance(r.get("respondent"), dict):
            item["user"] = {k: v for k, v in r["respondent"].items() if k in ("id", "email")}
        items.append(item)
    return validate_feedback({"v": 1, "kind": "feedback", "source": "hotjar-stub", "exported_at": export.get("exported_at", ""), "items": items})
