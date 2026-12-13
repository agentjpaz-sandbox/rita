"""A tiny in-memory index for the rig's lookup scripts: a glossary and a relationship graph.

It stands in for the masked index the source agent read. An empty index (the default) answers
nothing, and a script route then escalates to a model.
"""
from __future__ import annotations

import collections
import time


class Index:
    def __init__(self, glossary=None, entities=None, edges=None):
        self.glossary = list(glossary or [])     # [{"term", "definition", "aliases": [...]}]
        self.entities = list(entities or [])     # [{"kind", "name", "source"}]
        self.edges = [tuple(e) for e in edges or []]   # [(src name, rel, dst name)]

    def _entity(self, name: str):
        for e in self.entities:
            if e["name"].lower() == name.lower():
                return e
        return None

    def _neighbors(self, name: str) -> list[dict]:
        out = []
        for s, rel, d in self.edges:
            if s.lower() == name.lower():
                out.append({"rel": rel, "dir": "out", "name": d})
            elif d.lower() == name.lower():
                out.append({"rel": rel, "dir": "in", "name": s})
        return out

    def lookup(self, q: str, limit: int = 10) -> dict:
        t0 = time.perf_counter()
        ql = q.strip().lower()
        words = {w.strip("?.,") for w in ql.split()} | {ql}
        gl = [g for g in self.glossary
              if g["term"].lower() in words or any(a.lower() in words for a in g.get("aliases") or [])]
        ents = [dict(e, neighbors=self._neighbors(e["name"])) for e in self.entities if e["name"].lower() in words]
        return {"query": q, "glossary": gl[:limit], "entities": ents[:limit], "ms": round((time.perf_counter() - t0) * 1000, 2)}

    def path(self, a: str, b: str, max_hops: int = 4) -> dict:
        """Shortest relationship path from a to b (breadth first over the edges, either direction)."""
        t0 = time.perf_counter()
        start, goal = self._entity(a), self._entity(b)
        paths = []
        if start and goal:
            seen = {start["name"].lower()}
            queue = collections.deque([(start["name"], [])])
            while queue and not paths:
                name, hops = queue.popleft()
                if len(hops) >= max_hops:
                    continue
                for n in self._neighbors(name):
                    if n["name"].lower() in seen:
                        continue
                    seen.add(n["name"].lower())
                    src, dst = self._entity(name) or {"name": name}, self._entity(n["name"]) or {"name": n["name"]}
                    step = hops + [{"from": {"name": src["name"], "source": src.get("source", "")}, "rel": n["rel"],
                                    "dir": n["dir"], "to": {"name": dst["name"]}}]
                    if n["name"].lower() == goal["name"].lower():
                        paths.append(step)
                        break
                    queue.append((n["name"], step))
        return {"from": a, "to": b, "hops": len(paths[0]) if paths else None, "paths": paths,
                "ms": round((time.perf_counter() - t0) * 1000, 2)}
