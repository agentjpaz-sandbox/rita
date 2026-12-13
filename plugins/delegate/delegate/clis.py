"""The external model CLI behind one interface, the argv it is started with, and a fake.

Nothing here names a model. The brief carries the model and effort the profile resolved.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .guard_argv import CRED_ENV

GUARD_PATH = Path(__file__).with_name("guard.py")

# The only environment variables a delegated run may inherit, by name.
PASS_ENV = frozenset({"PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR"})
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_VALUE = re.compile(r"^[A-Za-z0-9._:/@+-]+$")


class ArgvError(ValueError):
    """The argv cannot be built safely from these inputs."""


def pass_env_names(extra: list[str] | tuple[str, ...] = ()) -> list[str]:
    """PASS_ENV plus caller-named extras. A name that looks like a credential is refused."""
    names = set(PASS_ENV)
    for name in extra:
        if not _ENV_NAME.match(name):
            raise ArgvError(f"not an environment variable name: {name!r}")
        if CRED_ENV.match(f"{name}=x"):
            raise ArgvError(f"refusing to pass a credential-shaped variable: {name}")
        names.add(name)
    return sorted(names)


def child_env(names: list[str], source: dict[str, str] | None = None) -> dict[str, str]:
    """The child's whole environment: the named variables and nothing else."""
    source = os.environ if source is None else source
    return {name: source[name] for name in names if name in source}


def guard_command() -> str:
    """The shell command the CLI runs before each tool call."""
    return shlex.join([sys.executable, str(GUARD_PATH)])


def build_argv(
    *,
    binary: str,
    worktree: Path,
    model: str,
    effort: str,
    env_names: list[str],
    last_message_file: Path,
    resume: str | None = None,
) -> list[str]:
    """The argv for one non-interactive run. The task goes on stdin, never in argv.

    Every restriction is a flag on this command line, independent of any user config file:
    user config and rules ignored, writes confined to the worktree, network off, no approval
    prompts (nothing to approve: what is not allowed is not possible), the environment filtered
    to named variables, and the command guard as a pre-tool hook.
    """
    for label, value in (("binary", binary), ("model", model), ("effort", effort)):
        if not value or value.startswith("-") or not _SAFE_VALUE.match(value):
            raise ArgvError(f"unsafe {label}: {value!r}")
    if resume is not None and (not resume or resume.startswith("-") or not _SAFE_VALUE.match(resume)):
        raise ArgvError(f"unsafe resume handle: {resume!r}")
    worktree = Path(worktree)
    if not worktree.is_absolute():
        raise ArgvError("the worktree path must be absolute")
    settings = {
        "sandbox_mode": "workspace-write",
        "approval_policy": "never",
        "model": model,
        "model_reasoning_effort": effort,
        "sandbox_workspace_write.network_access": False,
        "shell_environment_policy.inherit": "all",
        "shell_environment_policy.ignore_default_excludes": False,
        "shell_environment_policy.include_only": sorted(set(env_names)),
    }
    hook = '[{matcher=".*",hooks=[{type="command",command=' + json.dumps(guard_command()) + "}]}]"
    argv = [binary, "exec"]
    if resume is not None:
        argv += ["resume", resume]
    argv += ["--json", "--ignore-user-config", "--ignore-rules", "--dangerously-bypass-hook-trust", "-C", str(worktree)]
    for key, value in settings.items():
        argv += ["-c", f"{key}={json.dumps(value)}"]
    argv += ["-c", f"hooks.PreToolUse={hook}", "-o", str(last_message_file), "-"]
    return argv


@dataclass
class CliResult:
    exit_code: int | None
    timed_out: bool = False
    # Parsed JSON event lines from stdout, in order.
    events: list[dict] = field(default_factory=list)
    final_message: str = ""
    # A handle to continue the same conversation, when the CLI reported one.
    resume_handle: str | None = None
    started: bool = True
    error: str = ""


def usage_from(events: list[dict]) -> dict[str, int] | None:
    """Sum token usage over `turn.completed` events. None when no event carried usage:
    missing usage is unknown, not zero."""
    total = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_output_tokens": 0}
    seen = False
    for event in events:
        usage = event.get("usage") if event.get("type") == "turn.completed" else None
        if not isinstance(usage, dict):
            continue
        seen = True
        for key in total:
            value = usage.get(key, 0)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                total[key] += value
    return total if seen else None


class ExternalCli:
    """The interface the runner needs from a model CLI."""

    name = "external"

    def run(self, argv: list[str], *, task: str, cwd: Path, env: dict[str, str], timeout_s: float, last_message_file: Path) -> CliResult:
        raise NotImplementedError


class SubprocessCli(ExternalCli):
    """Runs the real CLI as a child process in its own process group."""

    def __init__(self, name: str = "external"):
        self.name = name

    def run(self, argv, *, task, cwd, env, timeout_s, last_message_file) -> CliResult:
        try:
            proc = subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, start_new_session=True,
            )
        except OSError as exc:
            return CliResult(exit_code=None, started=False, error=f"could not start {argv[0]}: {exc}")
        timed_out = False
        try:
            out, _ = proc.communicate(task, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            out, _ = proc.communicate()
        events = []
        for line in (out or "").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
        final = ""
        try:
            final = Path(last_message_file).read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
        handle = next((e.get("thread_id") for e in events if e.get("type") == "thread.started" and isinstance(e.get("thread_id"), str)), None)
        return CliResult(exit_code=None if timed_out else proc.returncode, timed_out=timed_out, events=events, final_message=final, resume_handle=handle)


class FakeCli(ExternalCli):
    """A scripted CLI for tests. Each call pops one step: a function given the worktree that
    does the "work" and returns a CliResult. Records every call."""

    name = "fake"

    def __init__(self, steps):
        self.steps = list(steps)
        self.calls: list[dict] = []

    def run(self, argv, *, task, cwd, env, timeout_s, last_message_file) -> CliResult:
        self.calls.append({"argv": list(argv), "task": task, "cwd": str(cwd), "env": dict(env), "timeout_s": timeout_s})
        if not self.steps:
            return CliResult(exit_code=None, started=False, error="the fake CLI has no scripted step left")
        return self.steps.pop(0)(Path(cwd))
