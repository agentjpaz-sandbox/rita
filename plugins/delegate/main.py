#!/usr/bin/env python3
"""delegate: hand a bounded task to another model's CLI in a sandbox. See README.md.

This file is the transport: it registers the four actions with the SDK and reads what only the
operator may set (`state_dir`, `operator_limit`) from the core. The logic is in `delegate/`.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import rita_sdk as rita  # noqa: E402

from delegate import meter, wire  # noqa: E402


class CoreMeter(meter.JsonlMeter):
    """One spend row per call of the external CLI: the full row in the plugin's own JSONL file, and
    the token counts to the core's meter, which prices them. A call that reported no usage still
    gets its JSONL row; the core's meter is not told a number nobody measured."""

    def emit(self, row):
        super().emit(row)
        if row.get("usage_known"):
            try:
                rita.api.call("meter.record", model=row["model"], input_tokens=row["input_tokens"] or 0,
                              output_tokens=row["output_tokens"] or 0, purpose="delegate",
                              list_price=row.get("billing") == "plan")
            except rita.ApiError as exc:
                print(f"delegate: the core meter refused a row: {exc}", file=sys.stderr)


def _state_dir():
    configured = rita.api.config("state_dir")
    if isinstance(configured, str) and configured:
        return Path(configured)
    try:
        found = rita.api.path("state")
    except rita.ApiError:
        return None
    return Path(found) if found else None


def _serve(name):
    @rita.action(name)
    def handler(args):
        try:
            if name in ("guard", "argv"):
                return wire.invoke(name, args)
            state = _state_dir()
            limit = rita.api.config("operator_limit")
            return wire.invoke(name, args, state_dir=state, operator_limit=limit if isinstance(limit, dict) else None,
                               spend=CoreMeter(state / "spend") if state else None)
        except wire.ActionError as exc:
            raise rita.ActionError(exc.code, exc.message) from None


for _name in wire.ACTIONS:
    _serve(_name)

if __name__ == "__main__":
    rita.run()
