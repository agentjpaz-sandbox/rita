"""The actions, independent of the transport. `main.py` serves them through the SDK.

Actions: list, validate, generate, new, test, start, stop.

`agents_dir` and `state_dir` are given by the caller of `invoke` (`main.py` reads them from the
core), never taken from an action's `args`: whoever can invoke `new` or `start` does not choose
where files are written.
"""

from __future__ import annotations

from pathlib import Path

from . import generate, registry, scaffold, schema, simulate

ACTIONS = ("list", "validate", "generate", "new", "test", "start", "stop")
DEFAULT_AGENTS_DIR = Path(__file__).resolve().parents[3] / "agents"
ARGS = {"list": set(), "validate": {"id"}, "generate": {"id"}, "new": {"id", "from", "skill"}, "test": {"id"},
        "start": {"id"}, "stop": {"id"}}


class ActionError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def invoke(action: str, args: dict, *, agents_dir: Path | None = None, state_dir: Path | None = None) -> dict:
    if action not in ACTIONS:
        raise ActionError("unknown_action", f"no action named {action}")
    if not isinstance(args, dict):
        raise ActionError("bad_args", "args must be an object")
    extra = sorted(set(args) - ARGS[action])
    if extra:
        raise ActionError("bad_args", f"{action} does not take {extra[0]!r}. Fix: directories are set in [config.agents], not by the caller.")
    agents_dir = Path(agents_dir or DEFAULT_AGENTS_DIR)
    try:
        if action == "list":
            return {"agents": registry.status(agents_dir, state_dir)}
        agent_id = args.get("id")
        if not isinstance(agent_id, str) or not agent_id:
            raise ActionError("bad_args", "args.id is required")
        if action in ("start", "stop"):
            if not state_dir:
                raise ActionError("bad_config", "no state directory. Fix: run under the core, or set state_dir in [config.agents].")
            return registry.start(agent_id, agents_dir, Path(state_dir)) if action == "start" else registry.stop(agent_id, Path(state_dir))
        if action == "validate":
            agent = schema.load(agent_id, agents_dir)
            return {"id": agent.id, "valid": True, "lineage": agent.lineage}
        if action == "generate":
            agent = schema.load(agent_id, agents_dir)
            return {"id": agent.id, "bundle": generate.bundle(agent), "files": generate.render(agent)}
        if action == "new":
            source = args.get("from") or scaffold.TEMPLATE
            written = scaffold.new(agent_id, source, agents_dir, skill=bool(args.get("skill")))
            return {"id": agent_id, "from": source, "written": [str(p) for p in written]}
        report = simulate.test_agent(agent_id, agents_dir)
        if not report["ok"]:
            # A failing agent test is an error reply, so `invoke` exits non-zero and the audit row says so.
            problems = [f"{r['scenario']}: {f}" for r in report["results"] for f in r["failures"]]
            problems += report.get("error", {}).get("problems", [])
            raise ActionError("test_failed", f"{agent_id}: {report['passed']} passed, {report['failed']} failed, {report['stub']} stub. " + "; ".join(problems))
        return report
    except schema.DefinitionError as exc:
        raise ActionError("invalid_definition", str(exc) + " " + "; ".join(exc.problems)) from None
    except scaffold.ScaffoldError as exc:
        raise ActionError("scaffold_refused", str(exc)) from None
    except registry.RegistryError as exc:
        raise ActionError("registry", str(exc)) from None
