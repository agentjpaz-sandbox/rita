"""Where the caller's verify command runs: untrusted code from the delegate's worktree.

`BwrapSandbox` is the real boundary. If it is not available the check fails with
`sandbox_unavailable`; it is never run without a sandbox.
"""

from __future__ import annotations

import os
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path

BWRAP = "/usr/bin/bwrap"
PRIVATE_HOME = "/tmp/verify-home"
STARTED = "delegate: verify sandbox started"


@dataclass
class VerifyResult:
    command: list[str]
    # clean | failed | errored. There is no "skipped": no verify command means no verify block.
    state: str
    exit_code: int | None
    output_tail: str = ""
    timed_out: bool = False
    sandbox: str = ""
    sandbox_unavailable: bool = False

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def bwrap_argv(command: list[str], worktree: Path, home: Path | None = None) -> list[str]:
    """Host read-only, the real home hidden, only the worktree writable, no network, private
    PID namespace and /dev. The command is an argv list; it is never joined into a shell string."""
    worktree = Path(worktree).resolve()
    home = (home or Path.home()).resolve()
    if not isinstance(command, list) or not command or not all(isinstance(c, str) and c for c in command) or command[0].startswith("-"):
        raise ValueError("the verify command must be a non-empty argv list whose program is not a flag")
    if home == Path("/") or home.is_relative_to(worktree):
        raise ValueError("the worktree must not contain the home directory")
    args = [BWRAP, "--ro-bind", "/", "/", "--tmpfs", "/tmp", "--tmpfs", str(home)]
    args += [
        "--bind", str(worktree), str(worktree),
        "--dir", PRIVATE_HOME,
        "--unshare-net",
        "--unshare-pid",
        "--dev", "/dev",
        "--proc", "/proc",
        "--die-with-parent",
        "--new-session",
        "--chdir", str(worktree),
        "--",
        "/bin/sh", "-c", f'echo "{STARTED}"; exec "$@"', "verify", *command,
    ]
    return args


def sandbox_env(source: dict[str, str] | None = None) -> dict[str, str]:
    source = os.environ if source is None else source
    return {"HOME": PRIVATE_HOME, "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": source.get("LANG", "C.UTF-8")}


def _tail(text: str, lines: int = 20) -> str:
    return "\n".join(text.splitlines()[-lines:])


def _run(argv: list[str], cwd: Path, env: dict[str, str], timeout_s: float) -> tuple[int | None, str, bool]:
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=timeout_s)
        return proc.returncode, out or "", False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, _ = proc.communicate()
        return None, out or "", True


class Sandbox:
    name = "none"

    def available(self) -> bool:
        raise NotImplementedError

    def run(self, command: list[str], worktree: Path, timeout_s: float) -> VerifyResult:
        raise NotImplementedError


class BwrapSandbox(Sandbox):
    name = "bwrap"

    def __init__(self, binary: str = BWRAP):
        self.binary = binary

    def available(self) -> bool:
        return os.path.isfile(self.binary) and os.access(self.binary, os.X_OK)

    def run(self, command, worktree, timeout_s) -> VerifyResult:
        if not self.available():
            return VerifyResult(command, "errored", None, f"{self.binary} is not installed; the check was not run", sandbox=self.name, sandbox_unavailable=True)
        try:
            argv = bwrap_argv(command, worktree)
        except ValueError as exc:
            return VerifyResult(command, "errored", None, str(exc), sandbox=self.name)
        argv[0] = self.binary
        try:
            code, out, timed_out = _run(argv, Path(worktree), sandbox_env(), timeout_s)
        except OSError as exc:
            return VerifyResult(command, "errored", None, str(exc), sandbox=self.name, sandbox_unavailable=True)
        if STARTED not in out:
            # bwrap itself failed before the command started: that is not a test result.
            return VerifyResult(command, "errored", code, _tail(out), timed_out, self.name, sandbox_unavailable=not timed_out)
        out = out.replace(STARTED + "\n", "", 1)
        if timed_out:
            return VerifyResult(command, "errored", None, _tail(out), True, self.name)
        return VerifyResult(command, "clean" if code == 0 else "failed", code, _tail(out), False, self.name)


class FakeSandbox(Sandbox):
    """For tests only: runs the command in the worktree with NO isolation, and says so in its name."""

    name = "fake-unsandboxed"

    def __init__(self, is_available: bool = True):
        self._available = is_available
        self.calls: list[list[str]] = []

    def available(self) -> bool:
        return self._available

    def run(self, command, worktree, timeout_s) -> VerifyResult:
        if not self._available:
            return VerifyResult(command, "errored", None, "sandbox unavailable", sandbox=self.name, sandbox_unavailable=True)
        self.calls.append(list(command))
        try:
            code, out, timed_out = _run(command, Path(worktree), {"PATH": os.environ.get("PATH", os.defpath)}, timeout_s)
        except OSError as exc:
            return VerifyResult(command, "errored", None, str(exc), sandbox=self.name)
        if timed_out:
            return VerifyResult(command, "errored", None, _tail(out), True, self.name)
        return VerifyResult(command, "clean" if code == 0 else "failed", code, _tail(out), False, self.name)
