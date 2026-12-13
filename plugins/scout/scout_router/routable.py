"""Which prompts are worth routing: not short ones, slash commands or system-generated text."""
from __future__ import annotations

MIN_CHARS = 8
SYSTEM_PREFIXES = ("<task-notification>", "<system-reminder>", "<local-command-")


def routable(prompt: str) -> bool:
    p = (prompt or "").strip()
    if len(p) < MIN_CHARS or p.startswith("/"):
        return False
    return not p.startswith(SYSTEM_PREFIXES)
