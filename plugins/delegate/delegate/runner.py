"""One delegated run: slot, fresh worktree, the external CLI, the patch, the sandboxed check.

Guarantees, each checked here rather than asked of the model:

- the work happens in a fresh detached worktree at a pinned base commit, never in the caller's checkout;
- the child's environment is a short list of named variables; the task goes on stdin;
- the delegate hands back a patch: if the worktree's HEAD moved, the run failed;
- the caller's verify command runs only inside the sandbox; no sandbox means the check failed;
- a failed check is a failed run; the patch's hash is the hash of the bytes on disk;
- a full slot cap refuses; every CLI invocation emits one spend row.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import subprocess
import uuid
from pathlib import Path

from . import clis, meter as _meter, slots as _slots
from .sandbox import BwrapSandbox, Sandbox

BRIEF_SCHEMA = "delegate-brief/v1"
RESULT_SCHEMA = "delegate-result/v1"
DEFAULT_TIMEOUT_S, MIN_TIMEOUT_S, MAX_TIMEOUT_S = 900, 10, 3600
DEFAULT_VERIFY_ROUNDS, MAX_VERIFY_ROUNDS = 2, 10
DEFAULT_VERIFY_TIMEOUT_S = 600


class BriefError(ValueError):
    pass


def _clamp(value, default, low, high, name):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BriefError(f"{name} must be a number")
    return max(low, min(high, value))


def validate_brief(brief: dict) -> dict:
    """Return a normalised brief or raise BriefError. Unknown keys are refused: a typo must not
    silently drop a restriction."""
    if not isinstance(brief, dict):
        raise BriefError("the brief must be an object")
    known = {"schema", "task", "repo", "base", "model", "effort", "timeout_s", "verify_cmd", "verify_rounds",
             "verify_timeout_s", "session", "slot_cap", "pass_env", "billing", "price_per_mtok", "binary"}
    unknown = sorted(set(brief) - known)
    if unknown:
        raise BriefError(f"unknown brief fields: {', '.join(unknown)}")
    if brief.get("schema", BRIEF_SCHEMA) != BRIEF_SCHEMA:
        raise BriefError(f"schema must be {BRIEF_SCHEMA}")
    out = {"schema": BRIEF_SCHEMA}
    for key in ("task", "repo", "model", "session"):
        value = brief.get(key)
        if not isinstance(value, str) or not value.strip():
            raise BriefError(f"{key} is required")
        out[key] = value
    out["effort"] = brief.get("effort", "medium")
    out["binary"] = brief.get("binary", "codex")
    base = brief.get("base", "HEAD")
    if not isinstance(base, str) or not base or base.startswith("-"):
        raise BriefError("base must be a commit or ref name and may not start with '-'")
    out["base"] = base
    out["timeout_s"] = _clamp(brief.get("timeout_s"), DEFAULT_TIMEOUT_S, MIN_TIMEOUT_S, MAX_TIMEOUT_S, "timeout_s")
    out["verify_timeout_s"] = _clamp(brief.get("verify_timeout_s"), DEFAULT_VERIFY_TIMEOUT_S, 1, MAX_TIMEOUT_S, "verify_timeout_s")
    out["verify_rounds"] = int(_clamp(brief.get("verify_rounds"), DEFAULT_VERIFY_ROUNDS, 0, MAX_VERIFY_ROUNDS, "verify_rounds"))
    verify = brief.get("verify_cmd")
    if verify is not None:
        if not isinstance(verify, list) or not verify or not all(isinstance(v, str) and v for v in verify):
            raise BriefError("verify_cmd must be a non-empty argv list, never a shell string")
        if verify[0].startswith("-"):
            raise BriefError("verify_cmd's program may not start with '-'")
    out["verify_cmd"] = verify
    out["slot_cap"] = brief.get("slot_cap")
    pass_env = brief.get("pass_env", [])
    if not isinstance(pass_env, list) or not all(isinstance(n, str) for n in pass_env):
        raise BriefError("pass_env must be a list of variable names")
    out["pass_env"] = pass_env
    out["billing"] = brief.get("billing", "plan")
    if out["billing"] not in ("plan", "metered", "none"):
        raise BriefError("billing must be plan, metered or none")
    out["price_per_mtok"] = brief.get("price_per_mtok")
    return out


def _git(cwd: Path, *args: str, binary: bool = False):
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} exited {proc.returncode}: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout if binary else proc.stdout.decode().strip()


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(value, sort_keys=True, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def run(
    brief: dict,
    *,
    state_dir: Path,
    cli: clis.ExternalCli,
    meter: _meter.Meter,
    sandbox: Sandbox | None = None,
    operator_limit: dict | None = None,
    now=_now,
    clock=None,
) -> dict:
    """Run one brief to the end and return a `delegate-result/v1`. Never raises for a problem
    with the brief or the run: those are `refused` and `failed` results."""
    state_dir = Path(state_dir)
    sandbox = sandbox or BwrapSandbox()
    run_id = uuid.uuid4().hex[:16]
    result = {"schema": RESULT_SCHEMA, "run_id": run_id, "status": "refused", "reason": "", "base_sha": None,
              "diff_path": None, "diff_sha256": None, "diff_bytes": None, "final_message": "", "verify": None,
              "usage": None, "worktree": None, "invocations": 0}

    def finish(status: str, reason: str = "") -> dict:
        result["status"], result["reason"] = status, reason
        _write_json(state_dir / "jobs" / f"{run_id}.json", result)
        return result

    try:
        brief = validate_brief(brief)
        env_names = clis.pass_env_names(brief["pass_env"])
    except (BriefError, clis.ArgvError) as exc:
        return finish("refused", str(exc))
    repo = Path(brief["repo"])
    if not repo.is_dir():
        return finish("refused", "repo is not a directory")

    cap, source = _slots.resolve_cap(brief["slot_cap"], operator=operator_limit, session=brief["session"],
                                     now=(clock() if clock else _dt.datetime.now(_dt.timezone.utc).timestamp()))
    try:
        slot = _slots.SlotPool(state_dir, brief["session"], cap, source).acquire()
    except _slots.SlotRefused as exc:
        return finish("refused", str(exc))

    with slot:
        try:
            base_sha = _git(repo, "rev-parse", "--verify", f"{brief['base']}^{{commit}}")
            worktree = (state_dir / "worktrees" / run_id).resolve()
            worktree.parent.mkdir(parents=True, exist_ok=True)
            _git(repo, "worktree", "add", "--detach", str(worktree), base_sha)
        except (RuntimeError, OSError) as exc:
            return finish("failed", f"could not prepare the worktree: {exc}")
        result["base_sha"], result["worktree"] = base_sha, str(worktree)
        runs = state_dir / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        last_message = runs / f"{run_id}.final.md"
        env = clis.child_env(env_names)
        usage_total: dict | None = None

        def invoke(task: str, kind: str, resume: str | None) -> clis.CliResult:
            nonlocal usage_total
            argv = clis.build_argv(binary=brief["binary"], worktree=worktree, model=brief["model"], effort=brief["effort"],
                                   env_names=env_names, last_message_file=last_message, resume=resume)
            res = cli.run(argv, task=task, cwd=worktree, env=env, timeout_s=brief["timeout_s"], last_message_file=last_message)
            usage = clis.usage_from(res.events)
            if usage is not None:
                usage_total = {k: (usage_total or {}).get(k, 0) + v for k, v in usage.items()}
            result["invocations"] += 1
            # One row per invocation, whatever happened to it.
            meter.emit(_meter.spend_row(
                ts=now(), session=brief["session"], run_id=run_id, provider=cli.name, model=brief["model"],
                effort=brief["effort"], invocation=kind, usage=usage, billing=brief["billing"],
                price_per_mtok=brief["price_per_mtok"], partial=res.timed_out or not res.started, exit_code=res.exit_code))
            result["usage"] = usage_total
            if res.final_message:
                result["final_message"] = res.final_message
            return res

        def collect_patch() -> str | None:
            """Record the patch. Returns a reason when the worktree shows the delegate committed."""
            if _git(worktree, "rev-parse", "HEAD") != base_sha:
                return "the delegate moved HEAD; it must hand back a patch, not commits"
            _git(worktree, "add", "-A")
            patch = _git(worktree, "diff", "--cached", "--binary", "--full-index", base_sha, binary=True)
            path = runs / f"{run_id}.diff"
            path.write_bytes(patch)
            result.update(diff_path=str(path), diff_sha256=hashlib.sha256(patch).hexdigest(), diff_bytes=len(patch))
            return None

        try:
            res = invoke(brief["task"], "start", None)
        except clis.ArgvError as exc:
            return finish("refused", str(exc))
        try:
            if not res.started:
                return finish("failed", res.error or "the CLI did not start")
            if res.timed_out:
                collect_patch()
                return finish("timeout", f"no answer within {brief['timeout_s']} s")
            if res.exit_code != 0:
                collect_patch()
                return finish("failed", f"the CLI exited {res.exit_code}")
            problem = collect_patch()
            if problem:
                return finish("failed", problem)
            if brief["verify_cmd"] is None:
                return finish("ok")
            rounds = 0
            while True:
                check = sandbox.run(brief["verify_cmd"], worktree, brief["verify_timeout_s"])
                result["verify"] = {**check.as_dict(), "rounds": rounds}
                if check.state == "clean":
                    return finish("ok")
                if check.sandbox_unavailable:
                    return finish("failed", "the verify sandbox is unavailable; the check was not run unsandboxed")
                if rounds >= brief["verify_rounds"] or res.resume_handle is None:
                    return finish("failed", f"the verify command did not pass ({check.state}, exit {check.exit_code})")
                rounds += 1
                feedback = f"The check `{' '.join(brief['verify_cmd'])}` did not pass (exit {check.exit_code}). Output tail:\n{check.output_tail}\nFix it."
                res = invoke(feedback, "resume", res.resume_handle)
                if not res.started or res.timed_out or res.exit_code != 0:
                    collect_patch()
                    return finish("timeout" if res.timed_out else "failed", "the CLI did not finish the fix round")
                problem = collect_patch()
                if problem:
                    return finish("failed", problem)
        except (RuntimeError, OSError) as exc:
            return finish("failed", f"internal error: {exc}")
