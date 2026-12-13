#!/usr/bin/env python3
"""Command guard for a delegated run: a deny list over the shape of a command.

Standard library only and runnable as a script: the delegated CLI runs it as a
pre-tool hook with the tool call as JSON on stdin, and exit 2 blocks the call
with stderr shown to the model. It only denies; passing it grants nothing.
Commands it cannot parse are denied (fail closed).

It is lexical. A command assembled at run time (a script written to disk and
then executed, a variable expanded by the shell) is not seen. The sandbox, not
this guard, is the boundary; the guard stops the obvious and says why.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys

if __package__:
    from .guard_argv import CRED_ENV, SHELLS, credential_reason, segments, shell_script
else:  # run by absolute script path, outside the package
    from guard_argv import CRED_ENV, SHELLS, credential_reason, segments, shell_script

KUBECTL_WRITE = {
    "apply", "delete", "scale", "exec", "patch", "replace", "edit", "create",
    "drain", "cordon", "uncordon", "taint", "label", "annotate", "cp", "debug",
    "attach", "port-forward", "set", "autoscale", "expose", "run",
}  # fmt: skip
HELM_WRITE = {"install", "upgrade", "uninstall", "delete", "rollback"}
VAULT_WRITE = {
    "write", "delete", "put", "patch", "destroy", "unseal", "revoke", "rekey",
    "create", "enable", "disable", "tune", "rotate",
}  # fmt: skip
VAULT_AREAS = {"kv", "policy", "token", "auth", "secrets", "operator", "lease", "login", "audit"}
WRAPPERS = {"sudo", "env", "command", "exec", "nohup", "time", "nice", "xargs", "timeout", "stdbuf"}


GUARDED_PROGS = {"kubectl", "helm", "vault", "git"}
# The delegate hands back a patch. It never commits, merges or rewrites history.
GIT_WRITE = {"commit", "merge", "rebase", "cherry-pick", "revert", "am", "tag"}
# Option flags (short and long) that consume the NEXT token, per wrapper.
WRAPPER_ARG_OPTS = {
    "sudo": {
        "-u",
        "-g",
        "-C",
        "-D",
        "-h",
        "-p",
        "-r",
        "-t",
        "-U",
        "-T",
        "--user",
        "--group",
        "--close-from",
        "--chdir",
        "--host",
        "--prompt",
        "--role",
        "--type",
        "--other-user",
        "--command-timeout",
    },
    "env": {"-u", "-C", "-S", "--unset", "--chdir", "--split-string"},
    "nice": {"-n", "--adjustment"},
    "timeout": {"-k", "-s", "--kill-after", "--signal"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "xargs": {
        "-a",
        "-d",
        "-E",
        "-e",
        "-I",
        "-i",
        "-L",
        "-l",
        "-n",
        "-P",
        "-s",
        "--arg-file",
        "--delimiter",
        "--max-args",
        "--max-procs",
        "--max-chars",
        "--max-lines",
    },
    "exec": {"-a"},
    "time": {"-f", "-o", "--format", "--output"},
    "command": set(),
    "nohup": set(),
}
KUBECTL_VALUE_FLAGS = {
    "-n",
    "--namespace",
    "--context",
    "--kubeconfig",
    "-s",
    "--server",
    "--cluster",
    "--user",
    "--as",
    "--as-group",
    "--as-uid",
    "--token",
    "--request-timeout",
    "-v",
    "-l",
    "--selector",
    "--cache-dir",
    "--certificate-authority",
    "--client-certificate",
    "--client-key",
    "--tls-server-name",
    "--profile",
    "--profile-output",
    "--log-flush-frequency",
}


def _basename(tok: str) -> str:
    return os.path.basename(tok)


def _strip_wrappers(words: list[str]) -> tuple[list[str], bool]:
    """Peel wrapper programs and their option arguments; return (words, stripped_any)."""
    wrapped = False
    while words and _basename(words[0]) in WRAPPERS:
        wrapped = True
        wrapper = _basename(words[0])
        words = words[1:]
        takes = WRAPPER_ARG_OPTS.get(wrapper, set())
        while words:
            w = words[0]
            if wrapper == "env" and CRED_ENV.match(w) is None and re.match(r"^[A-Za-z_]\w*=", w):
                words = words[1:]
            elif w.startswith("-") and w != "-":
                words = words[2:] if w in takes else words[1:]
            else:
                break
        if wrapper == "timeout" and words:
            words = words[1:]  # DURATION
    return words, wrapped


def _kubectl_sub(args: list[str]) -> str | None:
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("-"):
            i += 2 if a in KUBECTL_VALUE_FLAGS else 1
            continue
        return a
    return None


def _deny_words(words: list[str], depth: int = 0) -> str | None:
    reason = credential_reason(words)
    if reason:
        return reason
    words, wrapped = _strip_wrappers(words)
    if not words:
        return None
    prog, args = _basename(words[0]), words[1:]
    if prog in SHELLS and (script := shell_script(args)) is not None:
        return _shell_string(script, depth)
    if wrapped and prog not in GUARDED_PROGS and GUARDED_PROGS & {_basename(a) for a in args}:
        return "guarded program behind an unrecognised wrapper"
    plain = [a for a in args if not a.startswith("-")]
    if prog == "git" and plain[:1] == ["push"]:
        return "git push is forbidden"
    if prog == "git" and plain[:1] and plain[0] in GIT_WRITE:
        return f"git {plain[0]} is forbidden"
    if prog == "git" and plain[:1] == ["reset"] and "--hard" in args:
        return "git reset --hard is forbidden"
    if prog == "rm" and any(re.fullmatch(r"-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*|-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*", a) for a in args):
        return "rm -rf is forbidden"
    if prog == "git" and "push" in plain[:3]:
        return "git push is forbidden"
    if (
        prog == "git"
        and any(
            a in {"-f", "--force", "--force-with-lease", "--force-if-includes"} or a.startswith("+")
            for a in args
        )
        and "push" in args
    ):
        return "force-push is forbidden"
    if prog == "kubectl":
        sub = _kubectl_sub(args)
        if sub in KUBECTL_WRITE:
            return f"kubectl {sub} is forbidden"
        if sub == "rollout" and "restart" in plain:
            return "kubectl rollout restart is forbidden"
    if prog == "helm" and set(plain[:2]) & HELM_WRITE:
        return "helm mutation is forbidden"
    if (
        prog == "vault"
        and plain[:1]
        and plain[0] in VAULT_AREAS
        and (set(plain[1:3]) & VAULT_WRITE or plain[0] in {"login", "unseal"})
    ):
        return "vault write is forbidden"
    if prog == "vault" and plain[:1] and plain[0] in VAULT_WRITE:
        return "vault write is forbidden"
    return None


ROLLOUT_WRITE = {"restart", "undo", "pause", "resume"}
GIT_VALUE_FLAGS = {"-m", "--message", "-F", "--file", "--grep", "-S", "-G", "--author", "-C"}


def _whole_argv(words: list[str], depth: int = 0) -> str | None:
    """Fail-closed pass that does not trust the precise parse: a guarded program anywhere in
    argv followed by any token from its write set is denied. Shell strings are inspected."""
    for i, w in enumerate(words):
        prog = _basename(w)
        rest = words[i + 1 :]
        if prog == "env":
            for j, arg in enumerate(rest):
                script = None
                if arg in {"-S", "--split-string"} and j + 1 < len(rest):
                    script = rest[j + 1]
                elif arg.startswith("--split-string="):
                    script = arg.split("=", 1)[1]
                elif arg.startswith("-S"):
                    script = arg[2:]
                if script is not None and (reason := _shell_string(script, depth)):
                    return reason
        if prog in SHELLS and (script := shell_script(rest)) is not None:
            reason = _shell_string(script, depth)
            if reason:
                return reason
        if prog == "kubectl":
            hit = next((t for t in rest if t in KUBECTL_WRITE), None)
            if hit:
                return f"kubectl {hit} is forbidden"
            if "rollout" in rest and ROLLOUT_WRITE & set(rest):
                return "kubectl rollout mutation is forbidden"
        elif prog == "helm" and HELM_WRITE & set(rest):
            return "helm mutation is forbidden"
        elif prog == "vault" and VAULT_WRITE & set(rest):
            return "vault write is forbidden"
        elif prog == "git":
            skip = False
            for t in rest:
                if skip:
                    skip = False
                elif t in GIT_VALUE_FLAGS:
                    skip = True
                elif t == "push":
                    return "git push is forbidden"
    return None


MAX_SHELL_DEPTH = 5


def _shell_string(text: str, depth: int) -> str | None:
    """Classify a `sh -c` string; unbalanced quotes or excess nesting fail closed."""
    if depth >= MAX_SHELL_DEPTH:
        return "shell nesting too deep"
    try:
        shlex.split(text)
    except ValueError:
        return "unparseable shell string"
    return classify(text, depth + 1)


def classify(command: str, depth: int = 0) -> str | None:
    """Return a denial reason, or None when the command is not blocked here."""
    try:
        parts = segments(command)
    except ValueError:
        # A malformed command cannot safely be checked for credential-bearing words.
        return "unparseable command"
    for words in parts:
        reason = _deny_words(words, depth) or _whole_argv(words, depth)
        if reason:
            return reason
    return None


SHELL_TOOLS = {"bash", "shell", "local_shell", "exec_command", "exec", "shell_command"}
UNKNOWN = object()


def command_from(payload: object) -> object:
    """Return the command string, None for non-command tools, UNKNOWN if unrecognised.

    The payload shape is `tool_name` plus `tool_input.command` (or `cmd`). A shell-like
    tool whose command cannot be located is denied rather than passed.
    """
    if not isinstance(payload, dict):
        return UNKNOWN
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict):
        cmd = tool_input.get("command", tool_input.get("cmd"))
        if isinstance(cmd, list) and cmd and all(isinstance(c, str) for c in cmd):
            return shlex.join(cmd)
        if isinstance(cmd, str):
            return cmd
    name = str(payload.get("tool_name", "")).lower().rsplit(".", 1)[-1]
    if name in SHELL_TOOLS or "command" in str(tool_input) or "tool_name" not in payload:
        return UNKNOWN
    return None


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        print("delegate guard: unreadable hook payload; denied", file=sys.stderr)
        return 2
    command = command_from(payload)
    if command is UNKNOWN:
        print("delegate guard: unrecognised payload shape; denied", file=sys.stderr)
        return 2
    if command is None:
        return 0  # not a command-shaped tool call
    reason = classify(str(command))
    if reason:
        print(f"delegate guard: blocked ({reason})", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
