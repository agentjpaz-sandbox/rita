"""The decision: classify, pre-empt, walk the layers, plan a fan-out, time it.

Layer order for `layered` is rule, proven, knn, class. The single-layer strategies run one
layer and then fall to the default; an unknown strategy means `layered`; the llm layer is never
part of `layered`. A layer that raises is skipped and named in `errors`: the router fails open.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Callable, Iterable

from . import layers, policy
from .classify import classify
from .config import STRATEGIES


@dataclass
class Sources:
    """What the optional layers read. All absent by default, so only rule, class and default fire."""
    search: Callable | None = None      # kNN: search(task, k) -> [(episode, similarity)]
    runs: Iterable | Callable | None = None   # proven: graded runs, or a callable returning them
    ask: Callable | None = None         # llm: ask(prompt) -> text


def split(task: str) -> list[str] | None:
    """Fan-out plan: the task's markdown or numbered list items, when there are two or more."""
    items = [m.group(1).strip() for m in re.finditer(r"(?m)^\s*(?:[-*]|\d+[.)])\s+(.+)$", task)]
    return items if len(items) >= 2 else None


def decide(task: str, cfg, *, strategy: str | None = None, sources: Sources | None = None) -> dict:
    t0 = time.perf_counter()
    out = _decide(task, cfg, strategy, sources or Sources())
    out["ms"] = round((time.perf_counter() - t0) * 1000, 3)
    return out


def _decide(task: str, cfg, strategy: str | None, src: Sources) -> dict:
    strategy = strategy or cfg.strategy or "layered"
    classes = classify(task, cfg)
    alts: list = []
    errors: list = []
    chosen = None
    if set(cfg.preempt_deep) & set(classes) or policy.write_marker(task, cfg):
        # Labelled `rule` although no table rule fired: kept as the source has it.
        chosen = (cfg.preempt_route, "safety-sensitive: the strongest model handles it, behind the guard", 0.9, "rule")
    elif set(cfg.preempt_judgment) & set(classes):
        k = next(c for c in cfg.precedence if c in classes and c in cfg.preempt_judgment)
        chosen = (cfg.preempt_route, f"task class {k} needs judgment", 0.75, "class")
    order = STRATEGIES.get(strategy, STRATEGIES["layered"])
    for layer in order:
        if chosen:
            break
        r = None
        try:
            if layer == "rule":
                r = layers.rules(task, cfg)
                if r and r[0].startswith("script:") and (len(task.split()) > cfg.threshold("script_max_words", 25) or split(task)):
                    r = None  # scripts answer short questions, not multi-part work
            elif layer == "proven":
                runs = src.runs() if callable(src.runs) else src.runs
                r = layers.proven(classes, cfg, runs)
            elif layer == "knn":
                r = layers.knn(task, cfg, src.search)
                if r:
                    alts = [{"route": k, "score": round(v, 3)} for k, v in sorted(r[3].items(), key=lambda x: -x[1])]
                    r = r[:3] if r[2] >= cfg.threshold("knn_min_share", 0.45) else None
            elif layer == "llm":
                r = layers.llm(task, cfg, src.ask)
            elif layer == "class" and classes[0] in cfg.class_route:
                r = (cfg.class_route[classes[0]], f"task class {classes[0]}", 0.5)
        except Exception as e:  # a broken layer is no answer, never a failed decision
            errors.append(f"{layer}: {type(e).__name__}")
            r = None
        if r:
            chosen = (*r[:3], layer)
    if not chosen:
        chosen = (cfg.default, "default route", 0.4, "default")
    plan = split(task)
    parallel = None
    if plan:
        parallel = [{"task": t, "route": _decide(t, cfg, strategy, src)["route"]}
                    for t in plan[: cfg.threshold("max_workers", 6)]]
    return {"route": chosen[0], "model": None if chosen[0].startswith("script:") else chosen[0], "reason": chosen[1],
            "confidence": round(chosen[2], 2), "layer": chosen[3], "classes": classes, "alternatives": alts,
            "parallel": parallel, "strategy": strategy, "errors": errors}
