"""Shared fixtures: synthetic documents, a fixed clock, a small catalog. No network, no files
outside a temp directory, nothing deployment-specific."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "sdk", "python"))

from headroom import availability as av  # noqa: E402
from headroom import pools as pl  # noqa: E402
from headroom.route import PoolState  # noqa: E402
from headroom.service import ListLog, Service  # noqa: E402

NOW = 1_800_000_000.0


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def window_doc(percent=20.0, age=10.0, **over):
    doc = {
        "fetched_at": NOW - age,
        "last_error": None,
        "windows": {
            "weekly_all": {
                "percent": percent, "burn_pct_per_hour": 1.0, "seconds_to_reset": 86400.0,
                "pacing": {"elapsed_frac": 0.5},
            }
        },
    }
    doc.update(over)
    return doc


def plan_doc(percent=10.0, age=10.0, **over):
    doc = {
        "fetched_at": NOW - age, "stale": False, "error": None, "ordinary_usage_allowed": True,
        "rate_limit_reached": False,
        "windows": {
            "short": {"percent_used": percent, "seconds_to_reset": 3600.0, "window_minutes": 300.0},
            "long": {"percent_used": percent / 2, "seconds_to_reset": 86400.0, "window_minutes": 10080.0},
        },
    }
    doc.update(over)
    return doc


def hosted_doc(depth=0, age=5.0, **over):
    doc = {"healthy": True, "queue_depth": depth, "max_queue": 8, "checked_at": NOW - age}
    doc.update(over)
    return doc


def state(name="a", kind="plan", used=0.1, fresh=True, reachable=True, reset=3600.0):
    return PoolState(name, kind, used, 0.5, reset, 0.0, fresh, reachable)


def config(**over):
    cfg = {
        "task_kinds": {
            "build": [
                {"pool": "plan-a", "model": "balanced"},
                {"pool": "sub-b", "model": "deep"},
                {"pool": "local-c", "model": "local"},
            ],
            "default": [{"pool": "sub-b", "model": "balanced"}],
        },
        "pools": {
            "plan-a": {"kind": "plan", "cost_per_task": {"build": 0.01}},
            "sub-b": {"kind": "subscription"},
            "local-c": {"kind": "self_hosted"},
        },
        "pool_sources": {
            "plan-a": {"adapter": "plan_usage"},
            "sub-b": {"adapter": "window_usage", "slots": 2},
            "local-c": {"adapter": "self_hosted", "max_age_s": 120},
        },
    }
    cfg.update(over)
    return cfg


def all_docs():
    return {"plan-a": plan_doc(), "sub-b": window_doc(), "local-c": hosted_doc()}


def service(cfg=None, docs=None, clock=None, store=None):
    clock = clock or Clock()
    alerts = []
    registry = av.Registry(store or av.MemoryStore(), clock=clock, warn=alerts.append)
    reader = pl.FakeReader(all_docs() if docs is None else docs)
    svc = Service(config() if cfg is None else cfg, reader, registry, ListLog(), clock=clock, alert=alerts.append)
    svc.alerts = alerts
    return svc
