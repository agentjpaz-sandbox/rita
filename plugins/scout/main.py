#!/usr/bin/env python3
"""scout: a layered router. The only file here that touches the wire protocol (through the SDK).

- `prompt` -> a decision/v1 record and the context lines that carry it to the agent. The core's
  switch decides what happens to them: `shadow` records the route (`shadow_route`) and applies
  nothing; `enforce` applies the route and adds the context. A prompt that is not worth routing,
  or any failure in here, is no opinion: a router is a hint and fails open.
- action `decide` (args `{task, strategy?}`) -> the record and the context it would add.
- action `eval` (args `{only?}`) -> the scenario rig's scores with the fake model.

Settings are this plugin's `[config.scout]` profile section: `strategy`, `data_dir` (an
organisation's routing.toml and specialists.toml), `proven` (read graded runs from the store
under `runs/`), and table overrides `default`, `rules`, `routes`, `thresholds`.
"""
import json
import sys

import rita_sdk as rita

from scout_router import record
from scout_router.config import load_config
from scout_router.decide import Sources, decide
from scout_router.routable import routable

_cache = {}


def alert(text):
    print(f"scout: {text}", file=sys.stderr)


def settings():
    s = rita.api.config()
    return s if isinstance(s, dict) else {}


def router_config(s):
    """Compiled tables, rebuilt only when the settings that shape them change."""
    key = json.dumps({k: s.get(k) for k in ("data_dir", "strategy", "default", "rules", "routes", "thresholds")}, sort_keys=True, default=str)
    if _cache.get("key") != key:
        _cache["cfg"] = load_config(s.get("data_dir"), s)
        _cache["key"] = key
    return _cache["cfg"]


def sources(s):
    if not s.get("proven"):
        return Sources()
    return Sources(runs=lambda: [r.get("value") for r in rita.api.store_list("runs/") or [] if isinstance(r.get("value"), dict)])


def route_of(task, s, strategy=None):
    cfg = router_config(s)
    return record.to_record(decide(task, cfg, strategy=strategy, sources=sources(s)), task, cfg)


@rita.on("prompt")
def on_prompt(event):
    if not routable(event.prompt):
        return None
    try:
        rec = route_of(event.prompt, settings())
    except Exception as e:   # fail open: a router with a bug has no opinion
        alert(f"no decision: {type(e).__name__}: {e}")
        return None
    return {"route": rec, "context": record.context(rec)}


@rita.action("decide")
def act_decide(args):
    task = args.get("task") if isinstance(args, dict) else None
    if not isinstance(task, str) or not task.strip():
        raise rita.ActionError("bad_request", "decide needs args.task, a non-empty string")
    rec = route_of(task, settings(), args.get("strategy"))
    return {"route": rec, "context": record.context(rec), "routable": routable(task)}


@rita.action("eval")
def act_eval(args):
    from evalrig import run as rig   # the rig is not on the event path; imported on demand
    try:
        out = rig.run_scenarios(only=(args or {}).get("only"), judge=False)
    except KeyError as e:
        raise rita.ActionError("unknown_scenario", str(e))
    return {"total": out["total"], "passed": out["passed"], "n": out["n"], "usd": out["usd"], "judge": out["judge"],
            "scores": {i: s["score"] for i, s in out["scenarios"].items()},
            "failed_checks": {i: s["failed_checks"] for i, s in out["scenarios"].items() if s["failed_checks"]}}


if __name__ == "__main__":
    rita.run()
