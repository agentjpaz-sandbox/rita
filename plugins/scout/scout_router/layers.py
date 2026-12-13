"""The layers. Each returns `(route, reason, confidence)` (kNN adds its votes) or None.

Nothing here touches a database, an embedding model or a language model directly: the kNN
layer is given a `search` callable, the proven layer a list of graded runs, the llm layer an
`ask` callable. With none of them supplied those layers simply have no answer.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict


def rules(task: str, cfg):
    """The first rule, in file order, with any `when` keyword on word boundaries."""
    t = task.lower()
    for r in cfg.rules:
        hits = [w for w in r["when"] if re.search(r"\b" + re.escape(w.lower()) + r"\b", t)]
        if hits:
            return r["route"], f"rule matched {hits}", 0.6 + 0.1 * min(len(hits), 3)
    return None


def _json(v, empty):
    if isinstance(v, str):
        try:
            return json.loads(v or json.dumps(empty))
        except ValueError:
            return empty
    return v if v is not None else empty


def episode_route(row: dict, cfg) -> str:
    """What a past session actually used for a prompt: its label for the vote."""
    ep = cfg.episodes
    subs = _json(row.get("subagents"), [])
    models = {(s.get("model") or "").lower() for s in subs if isinstance(s, dict)}
    tools = _json(row.get("tools"), {})
    for needle, route in ep.get("model_routes") or []:
        if any(needle in m for m in models):
            return route
    n = sum(tools.values()) if isinstance(tools, dict) else 0
    if n <= ep.get("lookup_max_tool_calls", 3) and set(tools) <= set(ep.get("read_only_tools") or []):
        return ep.get("lookup_route", "script:lookup")
    return ep.get("fallback_route", cfg.default)


def knn(task: str, cfg, search):
    """Nearest past episodes vote, weighted by similarity and by how the episode went.
    `search(task, k)` returns `[(episode, similarity)]`; an episode is a dict with `subagents`,
    `tools`, `user_correction`, `had_error`. Returns `(route, reason, share, votes)`."""
    if search is None:
        return None
    hits = search(task, cfg.threshold("knn_k", 15))
    if not hits:
        return None
    votes = defaultdict(float)
    for row, sim in hits:
        if not row or sim < cfg.threshold("knn_min_similarity", 0.55):
            continue
        good = 1.0 if not row.get("user_correction") and not row.get("had_error") else cfg.threshold("knn_bad_weight", 0.3)
        votes[episode_route(row, cfg)] += sim * good
    if not votes:
        return None
    total = sum(votes.values())
    best = max(votes, key=votes.get)
    shares = {k: round(v / total, 2) for k, v in votes.items()}
    return best, f"{len(hits)} similar past episodes voted {shares}", votes[best] / total, dict(votes)


def proven(classes: list[str], cfg, runs):
    """Graded runs in this workspace: a route with enough trials and a good mean grade for one of
    the task's classes. `runs` is an iterable of `{"task_class", "route", "grade", "usd"}`."""
    if runs is None:
        return None
    groups = defaultdict(list)
    for r in runs:
        if r.get("grade") is None or r.get("task_class") not in classes:
            continue
        groups[r.get("route")].append(r)
    stats = []
    for route, rows in groups.items():
        n = len(rows)
        g = sum(float(r["grade"]) for r in rows) / n
        priced = [float(r["usd"]) for r in rows if r.get("usd") is not None]
        usd = sum(priced) / len(priced) if priced else 0.0
        if n >= cfg.threshold("proven_min_trials", 5) and g >= cfg.threshold("proven_min_grade", 0.8):
            stats.append((g - cfg.threshold("proven_cost_weight", 0.05) * usd, route, n, g))
    stats = [s for s in stats if s[1] in cfg.routes]
    if not stats:
        return None
    s = max(stats)
    return s[1], f"proven: {s[2]} graded runs at {s[3]:.0%} for {classes}", min(0.95, s[3])


LLM_PROMPT = (
    "Task: {task}\n\nPick the cheapest route that will do it well. Routes: {routes}. "
    "A script:* route answers a short lookup or data-model question with no model; the others are "
    "models from cheapest to strongest: mechanical and easy to check, self-contained with a clear "
    "spec, then design, debugging, incidents, judgment and safety. "
    'Reply JSON only: {{"route": "...", "why": "..."}}')


def llm(task: str, cfg, ask):
    """One small classifier call. `ask(prompt)` returns the model's text."""
    if ask is None:
        return None
    out = ask(LLM_PROMPT.format(task=task, routes=", ".join(cfg.routes)))
    try:
        j = json.loads(re.search(r"\{.*\}", out, re.S).group(0))
        if j["route"] in cfg.routes:
            return j["route"], f"classifier: {j.get('why', '')}", 0.7
    except Exception:
        pass
    return None
