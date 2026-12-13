#!/usr/bin/env python3
"""fake-infra: the deterministic infra provider. All wire handling is in shim.py."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import shim  # noqa: E402
from provider import FakeProvider  # noqa: E402

class _Replay:
    """stdin with one line pushed back (for the seeded bug above)."""

    def __init__(self, first, rest):
        self.first, self.rest = first, rest

    def readline(self):
        line, self.first = self.first, None
        return line if line is not None else self.rest.readline()


if __name__ == "__main__":
    provider = FakeProvider()
    # Seeded bugs for the conformance suite's red tests. This plugin is test-only; nothing real is behind it.
    provider.seeded_bug = os.environ.get("RITA_FAKE_INFRA_SEEDED_BUG", "")
    if provider.seeded_bug == "no-write-gate":
        provider.enforce_write_gate = False
    if provider.seeded_bug == "trusts-args":  # the bug: a grant id in the arguments is believed
        try:
            line = sys.stdin.readline()
            if json.loads(line).get("args", {}).get("grant_id"):
                provider.enforce_write_gate = False
        except ValueError:
            line = ""
        sys.stdin = _Replay(line, sys.stdin)
    sys.exit(shim.run(provider))
