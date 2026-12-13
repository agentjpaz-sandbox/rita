"""The only path to a model in the rig: budget check, mask in, call, price and record, scrub out.

The backend is a callable; `FakeModel` replays scripted turns so the scenarios run with no
network, no key and no spend. A real backend would sit behind the core's meter instead.
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

# USD per million tokens (input, output) for the three model aliases. Cache reads are priced at
# 0.1 x input; cache writes are folded into plain input. Changing this table moves the `cost`
# dimension of every score with no change in behaviour, so the baseline records it.
PRICES = {"fast": {"in": 1.0, "out": 5.0}, "balanced": {"in": 3.0, "out": 15.0}, "deep": {"in": 5.0, "out": 25.0}}
BUDGET = {"total_usd": 100.0, "per_run_usd": 2.0, "per_eval_usd": 10.0}
RESERVE_USD = 0.05


class OverBudget(Exception):
    pass


class Clock:
    """Run time. With a fake model the clock is advanced by each scripted turn's `seconds`, so
    latency scores are reproducible; `Clock(real=True)` reads the wall clock instead."""

    def __init__(self, real: bool = False):
        self.real, self.t = real, 0.0

    def now(self) -> float:
        return time.time() if self.real else self.t

    def advance(self, seconds: float) -> None:
        if not self.real:
            self.t += float(seconds or 0.0)


class Ledger:
    """Spend ledger and hard budget. Every model call is priced and recorded before it returns."""

    def __init__(self, prices: dict | None = None, total_usd: float = BUDGET["total_usd"]):
        self.prices, self.total_usd = prices or PRICES, total_usd
        self.rows: list[dict] = []
        self._lock = threading.Lock()

    def price(self, model_key: str, tin: int, tout: int, cache_read: int = 0) -> float:
        m = self.prices[model_key]
        return (tin * m["in"] + tout * m["out"] + cache_read * m["in"] * 0.1) / 1e6

    def spent(self) -> float:
        with self._lock:
            return sum(r["usd"] for r in self.rows)

    def remaining(self) -> float:
        return self.total_usd - self.spent()

    def record(self, model_key, tin, tout, cache_read, purpose, run_id=None) -> float:
        usd = self.price(model_key, tin, tout, cache_read)
        with self._lock:
            self.rows.append({"model": model_key, "tokens_in": tin, "tokens_out": tout, "cache_read": cache_read,
                              "usd": usd, "purpose": purpose, "run_id": run_id})
        return usd


def response(text: str = "", tools: list | None = None, usage: dict | None = None, seconds: float = 0.0):
    """A model response in the shape the agent loop reads."""
    content = []
    if text:
        content.append(SimpleNamespace(type="text", text=text))
    for i, t in enumerate(tools or []):
        content.append(SimpleNamespace(type="tool_use", id=f"tu{i}", name=t["name"], input=t.get("input") or {}))
    u = usage or {}
    return SimpleNamespace(
        content=content, stop_reason="tool_use" if tools else "end_turn", seconds=seconds,
        usage=SimpleNamespace(input_tokens=u.get("in", 0), output_tokens=u.get("out", 0),
                              cache_read_input_tokens=u.get("cache_read", 0), cache_creation_input_tokens=u.get("cache_write", 0)))


class FakeModel:
    """Replays scripted turns. `replays[scenario]` holds `main` (the coordinator), `delegate` (every
    sub-agent) and optionally `judge` (`{"score", "why"}`), each turn `{text?, tools?, usage, seconds}`.
    Stateless: the turn is the number of assistant messages already in the conversation."""

    def __init__(self, replays: dict):
        self.replays = replays

    def __call__(self, model_key, messages, system, tools, max_tokens, meta):
        rp = self.replays.get(meta.get("scenario")) or {}
        if meta.get("purpose") == "judge":
            j = rp.get("judge")
            if j is None:
                raise RuntimeError("no scripted judge")
            import json
            return response(json.dumps(j), usage={"in": 900, "out": 40}, seconds=1.0)
        script = rp.get("delegate" if meta.get("depth") else "main") or []
        turn = sum(1 for m in messages if m.get("role") == "assistant")
        if turn >= len(script):
            return response("(no scripted turn)", usage={"in": 0, "out": 0})
        t = script[turn]
        return response(t.get("text", ""), t.get("tools"), t.get("usage"), t.get("seconds", 0.0))


class ModelClient:
    def __init__(self, backend, masker, ledger: Ledger | None = None):
        self.backend, self.masker, self.ledger = backend, masker, ledger or Ledger()

    def call(self, model_key: str, messages: list, system: str = "", tools: list | None = None, max_tokens: int = 2048,
             purpose: str = "agent", run_id: str | None = None, run_cap: float | None = None, spent_in_run: float = 0.0,
             clock: Clock | None = None, meta: dict | None = None):
        if self.ledger.remaining() <= RESERVE_USD:
            raise OverBudget(f"workspace budget exhausted ({self.ledger.total_usd} USD)")
        if run_cap is not None and spent_in_run >= run_cap:
            raise OverBudget(f"run cap {run_cap} USD reached")
        msgs = self.masker.mask_obj(messages)
        r = self.backend(model_key, msgs, self.masker.mask(system), tools, max_tokens, {**(meta or {}), "purpose": purpose})
        u = r.usage
        usd = self.ledger.record(model_key, (u.input_tokens or 0) + (getattr(u, "cache_creation_input_tokens", 0) or 0),
                                 u.output_tokens or 0, getattr(u, "cache_read_input_tokens", 0) or 0, purpose, run_id)
        if clock is not None:
            clock.advance(getattr(r, "seconds", 0.0))
        for b in r.content:
            if getattr(b, "type", "") == "text":
                b.text = self.masker.mask(b.text)
        return r, usd

    def text(self, model_key: str, prompt: str, system: str = "", max_tokens: int = 1024, purpose: str = "util",
             meta: dict | None = None) -> tuple[str, float]:
        r, usd = self.call(model_key, [{"role": "user", "content": prompt}], system=system, max_tokens=max_tokens,
                           purpose=purpose, meta=meta)
        return "".join(b.text for b in r.content if getattr(b, "type", "") == "text"), usd
