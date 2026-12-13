"""Lexical helpers for the deny-only command guard; never execute input."""

from __future__ import annotations

import os
import re
import shlex

CRED_ENV = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:TOKEN|PASSWORD|PASSWD|SECRET|API_?KEY|ACCESS_KEY)"
    r"[A-Za-z0-9_]*=.+$|^(?:TOKEN|PASSWORD|PASSWD|SECRET|API_?KEY|ACCESS_KEY)=.+$",
    re.IGNORECASE,
)
CRED_FLAG = re.compile(
    r"^--?[a-z_-]*(?:token|password|passwd|secret|bearer|api[_-]?key|access[_-]?key)"
    r"[a-z_-]*(?:=.*)?$",
    re.IGNORECASE,
)
CRED_VALUE = re.compile(
    r"(?i)(?:proxy-)?authorization\s*:|\b(?:bearer|token)\s+[A-Za-z0-9._~+/=-]{8,}|"
    r"\b[a-z][a-z0-9+.-]*://[^/\s@]+@"
)
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}


def credential_reason(words: list[str]) -> str | None:
    """Reject credential syntax without ever including values in diagnostics."""
    for word in words:
        if CRED_ENV.match(word):
            return "credential assignment in command"
        if CRED_FLAG.match(word) and not word.startswith("--no-"):
            return "credential flag in argv"
        if CRED_VALUE.search(word):
            return "credential value in argv"
    for i, word in enumerate(words):
        if os.path.basename(word) in {"curl", "wget"}:
            for arg in words[i + 1 :]:
                if arg in {"--user", "--proxy-user", "--http-user", "--ftp-user"} or arg.startswith(
                    ("--user=", "--proxy-user=", "--http-user=", "--ftp-user=", "-u", "-U")
                ):
                    return "credential flag in argv"
    return None


def shell_script(args: list[str]) -> str | None:
    """Locate shell -c, including combined options such as bash -lc."""
    for i, arg in enumerate(args):
        if arg == "--":
            break
        if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", arg):
            return args[i + 1] if i + 1 < len(args) else None
    return None


def segments(command: str) -> list[list[str]]:
    """Separate shell operators while preserving quoted script/credential words."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    result: list[list[str]] = [[]]
    for word in lexer:
        if word and set(word) <= set(";&|\n"):
            result.append([])
        else:
            result[-1].append(word)
    return result
