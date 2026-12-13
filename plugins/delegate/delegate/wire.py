"""The four actions, independent of the transport. `main.py` serves them through the SDK.

Actions: `run` (a brief to its end), `guard` (classify one command), `argv` (show the argv a
brief would start, for review), `status` (a finished run's stored result).

`state_dir` and `operator_limit` are given by the caller of `invoke` (the plugin's `main.py` reads
them from the core), never taken from an action's `args`: whoever can invoke `run` must not be
able to raise its own slot cap or point the job files somewhere else.
"""

from __future__ import annotations

import json
from pathlib import Path

from . import clis, guard, meter, runner

ACTIONS = ("run", "guard", "argv", "status")
RUN_ARGS = {"brief"}


class ActionError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def invoke(action: str, args: dict, *, state_dir: Path | None = None, operator_limit: dict | None = None,
           cli: clis.ExternalCli | None = None, sandbox=None, spend: meter.Meter | None = None) -> dict:
    if action not in ACTIONS:
        raise ActionError("unknown_action", f"no action named {action}")
    if not isinstance(args, dict):
        raise ActionError("bad_args", "args must be an object")
    if action == "guard":
        command = args.get("command")
        if not isinstance(command, str):
            raise ActionError("bad_args", "args.command must be a string")
        reason = guard.classify(command)
        return {"decision": "deny", "reason": reason} if reason else {"decision": "none"}
    if action == "argv":
        try:
            brief = runner.validate_brief(args.get("brief"))
            return {"argv": clis.build_argv(
                binary=brief["binary"], worktree=Path("/worktree"), model=brief["model"], effort=brief["effort"],
                env_names=clis.pass_env_names(brief["pass_env"]), last_message_file=Path("/runs/final.md"))}
        except (runner.BriefError, clis.ArgvError) as exc:
            raise ActionError("bad_brief", str(exc)) from None
    if state_dir is None or not str(state_dir):
        raise ActionError("bad_config", "no state directory. Fix: run under the core, or set state_dir in [config.delegate].")
    state_dir = Path(state_dir)
    if action == "status":
        run_id = args.get("run_id")
        if not isinstance(run_id, str) or not run_id.isalnum():
            raise ActionError("bad_args", "args.run_id is required")
        try:
            return json.loads((state_dir / "jobs" / f"{run_id}.json").read_text(encoding="utf-8"))
        except OSError:
            raise ActionError("unknown_run", f"no run {run_id}") from None
    extra = sorted(set(args) - RUN_ARGS)
    if extra:
        raise ActionError("bad_args", f"run does not take {extra[0]!r}. Fix: pass only the brief; limits are set in [config.delegate].")
    brief = args.get("brief")
    if not isinstance(brief, dict):
        raise ActionError("bad_args", "args.brief must be an object")
    binary = brief.get("binary", "codex")
    return runner.run(
        brief,
        state_dir=state_dir,
        cli=cli or clis.SubprocessCli(name=Path(str(binary)).name),
        meter=spend or meter.JsonlMeter(state_dir / "spend"),
        sandbox=sandbox,
        operator_limit=operator_limit,
    )
