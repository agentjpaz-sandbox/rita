#!/usr/bin/env python3
"""agents: validate, generate, scaffold, test and register agent definitions. See README.md.

This file is the transport: it registers the actions with the SDK and reads what only the operator
may set (`agents_dir`, `state_dir`) from the core. The logic is in `agentdef/`.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import rita_sdk as rita  # noqa: E402

from agentdef import wire  # noqa: E402


def _dir(key, well_known=None):
    configured = rita.api.config(key)
    if isinstance(configured, str) and configured:
        return Path(configured)
    if well_known:
        try:
            found = rita.api.path(well_known)
        except rita.ApiError:
            return None
        return Path(found) if found else None
    return None


def _serve(name):
    @rita.action(name)
    def handler(args):
        try:
            return wire.invoke(name, args, agents_dir=_dir("agents_dir"), state_dir=_dir("state_dir", "state"))
        except wire.ActionError as exc:
            raise rita.ActionError(exc.code, exc.message) from None


for _name in wire.ACTIONS:
    _serve(_name)

if __name__ == "__main__":
    rita.run()
