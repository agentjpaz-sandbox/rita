"""What the router says about policy: write markers and refusal patterns, both from data."""
from __future__ import annotations


def write_marker(task: str, cfg) -> bool:
    return bool(cfg.write_markers and cfg.write_markers.search(task))


def refusals(task: str, cfg) -> list[dict]:
    """`[{"tag", "name"}]` for every refusal pattern the task matches, in file order."""
    return [{"tag": r["tag"], "name": r["name"]} for r in cfg.refuse if r["rx"].search(task)]


def policy_tags(task: str, cfg) -> list[str]:
    return [r["tag"] for r in refusals(task, cfg)]
