"""Step 0: task classes. Every class whose regex matches the lowercased task, in precedence order."""
from __future__ import annotations

GENERAL = "general"


def classify(task: str, cfg) -> list[str]:
    t = task.lower()
    found = [k for k, rx in cfg.class_rx.items() if rx.search(t)]
    return sorted(found, key=cfg.precedence.index) if found else [GENERAL]
