"""`owner`: the specialist that should take a task, from the catalog (data, not code)."""
from __future__ import annotations

import re


def owner(task: str, kind: str, cfg) -> str | None:
    t = task.lower()
    best, best_hits = None, 0
    for s in cfg.specialists:
        hits = sum(1 for w in s["when"] if re.search(r"\b" + re.escape(w.lower()) + r"\b", t))
        if hits > best_hits:
            best, best_hits = s["name"], hits
    return best or cfg.owner_by_kind.get(kind)
