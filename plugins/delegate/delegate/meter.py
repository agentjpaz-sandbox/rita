"""One spend row per invocation of the external CLI.

Costs are integers in micro-dollars. A plan login is billed 0 and carries a separate list-price
estimate; a model with no price has no estimate (`None`), never an estimate of zero.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
from pathlib import Path


def _micros(tokens: int, usd_per_mtok) -> int:
    # usd per million tokens * tokens = micro-dollars
    return int(round(tokens * float(usd_per_mtok)))


def spend_row(
    *,
    ts: str,
    session: str,
    run_id: str,
    provider: str,
    model: str,
    effort: str,
    invocation: str,
    usage: dict | None,
    billing: str = "plan",
    price_per_mtok: dict | None = None,
    partial: bool = False,
    exit_code: int | None = None,
) -> dict:
    """`usage` is the CLI's own report or None. `billing` is `plan` (flat login: usd 0),
    `metered` (usd is the list price) or `none` (self-hosted)."""
    if billing not in ("plan", "metered", "none"):
        raise ValueError(f"unknown billing {billing!r}")
    row = {
        "v": 1,
        "kind": "spend",
        "ts": ts,
        "session": session,
        "run_id": run_id,
        "agent": "delegate",
        "purpose": "delegate",
        "provider": provider,
        "model": model,
        "effort": effort,
        "invocation": invocation,
        "billing": billing,
        "partial": partial,
        "exit_code": exit_code,
        "usage_known": usage is not None,
        "input_tokens": None,
        "cached_input_tokens": None,
        "output_tokens": None,
        "reasoning_output_tokens": None,
        "usd_micros": None,
        "equivalent_usd_micros": None,
        "price_source": "none",
        "estimate": True,
    }
    if usage is None:
        # The call happened and reported nothing. The row exists; its cost is unknown.
        return row
    cached = usage.get("cached_input_tokens", 0)
    uncached = max(0, usage.get("input_tokens", 0) - cached)  # input_tokens includes the cached part
    row.update(
        input_tokens=usage.get("input_tokens", 0),
        cached_input_tokens=cached,
        output_tokens=usage.get("output_tokens", 0),
        reasoning_output_tokens=usage.get("reasoning_output_tokens", 0),
    )
    price = price_per_mtok if isinstance(price_per_mtok, dict) else None
    if price is not None and all(isinstance(price.get(k), (int, float)) for k in ("input", "output")):
        row["equivalent_usd_micros"] = (
            _micros(uncached, price["input"])
            + _micros(cached, price.get("cached_input", price["input"]))
            + _micros(row["output_tokens"], price["output"])
        )
        row["price_source"] = str(price.get("source", "profile"))
    if billing == "metered":
        row["usd_micros"] = row["equivalent_usd_micros"]
    else:
        row["usd_micros"] = 0
    return row


class Meter:
    def emit(self, row: dict) -> None:
        raise NotImplementedError


class ListMeter(Meter):
    def __init__(self):
        self.rows: list[dict] = []

    def emit(self, row: dict) -> None:
        self.rows.append(row)


class JsonlMeter(Meter):
    """Appends rows to `spend-<UTC date>.jsonl`. Stands in for the core meter until it is wired."""

    def __init__(self, directory: Path):
        self.dir = Path(directory)

    def emit(self, row: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        day = str(row.get("ts", ""))[:10] or _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")
        line = json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n"
        fd = os.open(self.dir / f"spend-{day}.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)
