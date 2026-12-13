"""What may not leave: anything under orgs/, anything that looks like a secret or a personal
reference, and any organisation identifier on the configured deny-list.

Findings name kinds and files, never values: a message produced here never repeats what it found.
"""
import hashlib
import re

import rita_mask   # the SDK's masking library; a missing one raises: no audit means no sharing


def leaks(text):
    """The strict leak audit of `rita_mask`, the table the built-in mask guard also reads."""
    return rita_mask.leaks(text, strict=True)

_TOKEN = re.compile(r"[a-z0-9][a-z0-9._-]*[a-z0-9]|[a-z0-9]")


def under_orgs(path):
    """True for any path inside an organisation module."""
    parts = [p for p in str(path).replace("\\", "/").split("/") if p not in ("", ".")]
    return "orgs" in parts


class DenyList:
    """Organisation identifiers that may not appear in anything shared.

    One entry per line; `#` starts a comment. A plain entry is matched case-insensitively as a
    whole word or dotted suffix. An entry `sha256:<hex>` is matched against the hash of every
    lower-cased token and dotted part, so the list can be kept without naming what it guards.
    """

    def __init__(self, entries=()):
        self.plain, self.hashed = [], set()
        for raw in entries:
            entry = raw.split("#", 1)[0].strip().lower()
            if not entry:
                continue
            if entry.startswith("sha256:"):
                self.hashed.add(entry[7:])
            else:
                self.plain.append(re.compile(r"(?<![a-z0-9])" + re.escape(entry) + r"(?![a-z0-9])"))

    @classmethod
    def load(cls, paths):
        entries = []
        for path in paths or ():
            with open(path, encoding="utf-8") as f:
                entries += f.read().splitlines()
        return cls(entries)

    def __len__(self):
        return len(self.plain) + len(self.hashed)

    def hits(self, text):
        """How many deny-listed identifiers `text` holds. A count: the entry is never echoed."""
        low = (text or "").lower()
        n = sum(1 for pattern in self.plain if pattern.search(low))
        if self.hashed:
            tokens = set()
            for token in _TOKEN.findall(low):
                tokens.add(token)
                tokens.update(part for part in re.split(r"[._-]", token) if part)
                pieces = token.split(".")
                tokens.update(".".join(pieces[i:]) for i in range(1, len(pieces)))
            n += sum(1 for t in tokens if hashlib.sha256(t.encode()).hexdigest() in self.hashed)
        return n
