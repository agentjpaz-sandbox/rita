"""Rule tables and the specialist catalog, loaded from data files once and compiled.

`load_config(data_dir)` reads `routing.toml` and `specialists.toml`. A file missing from
`data_dir` falls back to the neutral example shipped in `../data`; `overrides` (the plugin's
profile section) replaces top-level routing keys (`strategy`, `default`, `rules`, ...) and merges
`thresholds`. Nothing here reads the environment.
"""
from __future__ import annotations

import os
import re
import tomllib

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")
STRATEGIES = {"rules": ["rule"], "knn": ["knn"], "proven": ["proven"], "llm": ["llm"],
              "layered": ["rule", "proven", "knn", "class"]}
OVERRIDABLE = ("strategy", "default", "routes", "rules")


class ConfigError(ValueError):
    pass


def _read(data_dir: str | None, name: str) -> dict:
    for d in (data_dir, DATA_DIR):
        if d and os.path.isfile(os.path.join(d, name)):
            with open(os.path.join(d, name), "rb") as f:
                return tomllib.load(f)
    raise ConfigError(f"no {name} in {data_dir or DATA_DIR}")


class RouterConfig:
    def __init__(self, routing: dict, specialists: dict | None = None):
        specialists = specialists or {}
        self.raw = routing
        self.strategy = routing.get("strategy", "layered")
        self.default = routing["default"]
        self.routes = list(routing["routes"])
        self.thresholds = dict(routing.get("thresholds") or {})
        cl = routing.get("classes") or {}
        self.precedence = list(cl.get("precedence") or [])
        self.class_rx = {k: re.compile(r"\b(" + v + r")\b") for k, v in (cl.get("regex") or {}).items()}
        self.class_route = dict(cl.get("route") or {})
        self.class_kind = dict(cl.get("kind") or {})
        self.preempt_deep = list(cl.get("preempt_deep") or [])
        self.preempt_judgment = list(cl.get("preempt_judgment") or [])
        self.preempt_route = cl.get("preempt_route", self.default)
        self.rules = [{"when": [str(w) for w in r["when"]], "route": r["route"]} for r in routing.get("rules") or []]
        self.episodes = dict(routing.get("episodes") or {})
        pol = routing.get("policy") or {}
        markers = list(pol.get("write_markers") or [])
        self.write_markers = re.compile(r"(?i)\b(" + "|".join(markers) + r")\b") if markers else None
        self.refuse = [{"tag": r["tag"], "name": r.get("name", r["tag"]), "rx": re.compile(r["regex"])} for r in pol.get("refuse") or []]
        self.specialists = [{"name": s["name"], "when": [str(w) for w in s.get("when") or []]}
                            for s in specialists.get("specialist") or []]
        self.owner_by_kind = dict(specialists.get("by_kind") or {})
        self._check()

    def _check(self):
        missing = set(self.class_rx) - set(self.precedence)
        if missing:
            raise ConfigError(f"classes without a precedence: {sorted(missing)}")
        used = {self.default, self.preempt_route, *self.class_route.values(), *(r["route"] for r in self.rules)}
        unknown = used - set(self.routes)
        if unknown:
            raise ConfigError(f"routes used but not listed in `routes`: {sorted(unknown)}")

    def threshold(self, name: str, default):
        return self.thresholds.get(name, default)


def load_config(data_dir: str | None = None, overrides: dict | None = None) -> RouterConfig:
    routing = dict(_read(data_dir, "routing.toml"))
    for k in OVERRIDABLE:
        if overrides and overrides.get(k) is not None:
            routing[k] = overrides[k]
    if overrides and isinstance(overrides.get("thresholds"), dict):
        routing["thresholds"] = {**(routing.get("thresholds") or {}), **overrides["thresholds"]}
    return RouterConfig(routing, _read(data_dir, "specialists.toml"))
