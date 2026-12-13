"""Capacity readings: turn usage snapshots into PoolState.

Each provider has a probe (in the deployment, not here) that writes a snapshot document. An
adapter parses one documented shape. Anything missing, malformed, mistyped, non-finite, stale
(older than max_age_s, default 1800 s) or dated in the future becomes an UNREACHABLE pool with
used_frac 1.0. Missing data is never headroom.

Adapters (neutral names; the shapes are the contract):

  window_usage  {fetched_at, last_error, windows: {<name>: {percent, burn_pct_per_hour,
                 seconds_to_reset, pacing: {elapsed_frac}}}}            -> kind subscription
  plan_usage    {fetched_at, stale, error, ordinary_usage_allowed, rate_limit_reached,
                 windows: {<name>: {percent_used, seconds_to_reset, window_minutes}}} -> kind plan
  api_budget    {spent_usd, budget_usd, fetched_at, period_start?, period_end?}  -> kind api_budget
  self_hosted   {healthy, queue_depth, max_queue, checked_at}           -> kind self_hosted
  engine_gauges {running, waiting, kv_pct?, sampled_at}                 -> kind self_hosted

Documents come from a Reader: `read(pool_name, entry) -> dict | None`. FileReader reads the JSON
file named by the entry's `path`; FakeReader serves canned documents in tests.
"""
import datetime as dt
import json
import math

from . import admit as adm
from . import engine
from .route import PoolState

DEFAULT_MAX_AGE_S = 1800.0
SKEW_S = 60.0
BURN_LOOKBACK_S = 6 * 3600.0
BURN_MIN_SPAN_S = 900.0

ADAPTER_KINDS = {
    "window_usage": "subscription",
    "plan_usage": "plan",
    "api_budget": "api_budget",
    "self_hosted": "self_hosted",
    "engine_gauges": "self_hosted",
}
# Adapters laddered even without an allowance document.
CONTROLLER_ADAPTERS = frozenset({"window_usage"})


def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _fresh(at, now, max_age_s):
    """A reading counts only when it is dated, not old, and not from the future."""
    return at is not None and now - at <= max_age_s and at <= now + SKEW_S


def unreachable(name, kind, note="no reading"):
    return PoolState(
        name=name, kind=kind, used_frac=1.0, elapsed_frac=0.0, seconds_to_reset=0.0,
        burn_per_h=0.0, fresh=False, reachable=False, note=note,
    )


def from_window_usage(doc, window, now, max_age_s, *, name):
    fetched_at = _num(doc.get("fetched_at"))
    windows = doc.get("windows")
    data = windows.get(window) if isinstance(windows, dict) else None
    if not isinstance(data, dict):
        return unreachable(name, "subscription", f"window {window!r} missing")
    if doc.get("last_error"):
        return unreachable(name, "subscription", "probe reported an error")
    pacing = data.get("pacing")
    figures = (
        fetched_at,
        _num(data.get("percent")),
        _num(data.get("burn_pct_per_hour")),
        _num(data.get("seconds_to_reset")),
        _num(pacing.get("elapsed_frac")) if isinstance(pacing, dict) else None,
    )
    if any(v is None for v in figures):
        return unreachable(name, "subscription", "a figure is missing or not a number")
    _, percent, burn, reset, elapsed = figures
    fresh = _fresh(fetched_at, now, max_age_s)
    return PoolState(
        name=name, kind="subscription", used_frac=percent / 100.0, elapsed_frac=elapsed,
        seconds_to_reset=reset, burn_per_h=burn / 100.0, fresh=fresh, reachable=True,
        note="" if fresh else "reading is old or future-dated",
    )


def burn_from_history(samples, now, lookback_s=BURN_LOOKBACK_S):
    """Plan fraction per hour over recent (ts, percent_used) samples: only those since the last
    drop (a window reset) and within lookback_s; under two samples or a span under
    BURN_MIN_SPAN_S is 0.0."""
    pts = sorted((float(t), float(p)) for t, p in samples if now - lookback_s <= t <= now)
    start = 0
    for i in range(1, len(pts)):
        if pts[i][1] < pts[i - 1][1]:
            start = i
    pts = pts[start:]
    if len(pts) < 2 or pts[-1][0] - pts[0][0] < BURN_MIN_SPAN_S:
        return 0.0
    rise = max(0.0, pts[-1][1] - pts[0][1])
    return rise / 100.0 / ((pts[-1][0] - pts[0][0]) / 3600.0)


def binding_window(doc):
    """(percent_used, seconds_to_reset, window_minutes) of the most used window (ties: the
    sooner reset), or None when no window parses."""
    windows = doc.get("windows")
    if not isinstance(windows, dict):
        return None
    best = None
    for raw in windows.values():
        if not isinstance(raw, dict):
            continue
        row = (_num(raw.get("percent_used")), _num(raw.get("seconds_to_reset")), _num(raw.get("window_minutes")))
        if any(v is None for v in row):
            continue
        if best is None or row[0] > best[0] or (row[0] == best[0] and row[1] < best[1]):
            best = row
    return best


def from_plan_usage(doc, now, max_age_s, *, name, history=None):
    fetched_at = _num(doc.get("fetched_at"))
    best = binding_window(doc)
    if best is None or fetched_at is None:
        return unreachable(name, "plan", "no usable window or no fetch time")
    if doc.get("error"):
        return unreachable(name, "plan", "probe reported an error")
    percent, reset, minutes = best
    used = percent / 100.0
    if doc.get("ordinary_usage_allowed") is False or doc.get("rate_limit_reached"):
        used = 1.0
    elapsed = 0.0 if minutes <= 0 else min(1.0, max(0.0, 1.0 - reset / (minutes * 60.0)))
    fresh = _fresh(fetched_at, now, max_age_s) and not doc.get("stale")
    return PoolState(
        name=name, kind="plan", used_frac=used, elapsed_frac=elapsed, seconds_to_reset=reset,
        burn_per_h=burn_from_history(history or [], now), fresh=fresh, reachable=True,
        note="" if fresh else "reading is old, future-dated or marked stale",
    )


def month_bounds(now):
    """[start, end) of the UTC calendar month holding `now`: the api_budget default period."""
    t = dt.datetime.fromtimestamp(now, dt.timezone.utc)
    start = t.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(year=start.year + (start.month == 12), month=start.month % 12 + 1)
    return start.timestamp(), end.timestamp()


def from_api_budget(doc, now, max_age_s, *, name):
    spent, budget, fetched = _num(doc.get("spent_usd")), _num(doc.get("budget_usd")), _num(doc.get("fetched_at"))
    if spent is None or budget is None or fetched is None:
        return unreachable(name, "api_budget", "a figure is missing or not a number")
    if budget <= 0.0 or spent < 0.0:
        return unreachable(name, "api_budget", "budget is not positive or spend is negative")
    start, end = _num(doc.get("period_start")), _num(doc.get("period_end"))
    if start is None or end is None:
        start, end = month_bounds(now)
    if end <= start:
        return unreachable(name, "api_budget", "period is empty")
    used = spent / budget
    hours = max(0.0, now - start) / 3600.0
    fresh = _fresh(fetched, now, max_age_s)
    return PoolState(
        name=name, kind="api_budget", used_frac=used,
        elapsed_frac=min(1.0, max(0.0, (now - start) / (end - start))),
        seconds_to_reset=max(0.0, end - now), burn_per_h=used / hours if hours > 0.0 else 0.0,
        fresh=fresh, reachable=True, note="" if fresh else "reading is old or future-dated",
    )


def from_self_hosted(doc, now, max_age_s, *, name):
    healthy = doc.get("healthy")
    depth, cap, checked = _num(doc.get("queue_depth")), _num(doc.get("max_queue")), _num(doc.get("checked_at"))
    if not isinstance(healthy, bool) or depth is None or cap is None or checked is None:
        return unreachable(name, "self_hosted", "a field is missing or mistyped")
    if not healthy:
        return unreachable(name, "self_hosted", "probe says unhealthy")
    if cap <= 0 or depth >= cap:
        return unreachable(name, "self_hosted", "queue is full")
    fresh = _fresh(checked, now, max_age_s)
    return PoolState(
        name=name, kind="self_hosted", used_frac=min(1.0, max(0.0, depth / cap)), elapsed_frac=0.0,
        seconds_to_reset=0.0, burn_per_h=0.0, fresh=fresh, reachable=True,
        note="" if fresh else "reading is old or future-dated",
    )


def from_engine_gauges(doc, now, max_age_s, *, name, slots=None):
    """A serving engine's gauges. Only `free` and `busy` are room; `saturated` and `unknown`
    are not."""
    state = engine.headroom_of(doc, now, slots=slots, max_age_s=max_age_s)
    if state in ("unknown", "saturated"):
        return unreachable(name, "self_hosted", f"engine headroom is {state}")
    running = float(doc["running"])
    used = min(1.0, running / slots) if slots else 0.0
    return PoolState(
        name=name, kind="self_hosted", used_frac=used, elapsed_frac=0.0, seconds_to_reset=0.0,
        burn_per_h=0.0, fresh=True, reachable=True, note=f"engine {state}",
    )


# -- readers ---------------------------------------------------------------------------------


class FakeReader:
    """Canned documents by pool name. A missing name reads as None; an Exception value is raised."""

    def __init__(self, docs=None, histories=None):
        self.docs = dict(docs or {})
        self.histories = dict(histories or {})
        self.reads = []

    def read(self, pool_name, entry):
        self.reads.append(pool_name)
        doc = self.docs.get(pool_name)
        if isinstance(doc, Exception):
            raise doc
        return doc

    def history(self, pool_name, entry):
        return self.histories.get(pool_name, [])


class FileReader:
    """Reads the JSON file at the entry's `path` (and JSONL {ts, percent_used} at `history_path`)."""

    def read(self, pool_name, entry):
        path = entry.get("path")
        if not isinstance(path, str) or not path:
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def history(self, pool_name, entry):
        path = entry.get("history_path")
        out = []
        if not isinstance(path, str) or not path:
            return out
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict):
                        t, p = _num(row.get("ts")), _num(row.get("percent_used"))
                        if t is not None and p is not None:
                            out.append((t, p))
        except OSError:
            return []
        return out


def _max_age(entry):
    value = _num(entry.get("max_age_s"))
    return value if value is not None and value > 0 else DEFAULT_MAX_AGE_S


def load_pools(spec, now, reader):
    """PoolState per pool_sources entry. Never raises: every failure is an unreachable pool."""
    pools = {}
    for name, entry in (spec or {}).items():
        if not isinstance(entry, dict):
            pools[name] = unreachable(name, "subscription", "pool source is not an object")
            continue
        adapter = entry.get("adapter")
        kind = ADAPTER_KINDS.get(adapter) if isinstance(adapter, str) else None
        if kind is None:
            pools[name] = unreachable(name, "subscription", f"unknown adapter {adapter!r}")
            continue
        try:
            doc = reader.read(name, entry)
            if not isinstance(doc, dict):
                pools[name] = unreachable(name, kind, "snapshot missing or not an object")
                continue
            max_age_s = _max_age(entry)
            if adapter == "window_usage":
                window = entry.get("window")
                window = window if isinstance(window, str) and window else "weekly_all"
                pools[name] = from_window_usage(doc, window, now, max_age_s, name=name)
            elif adapter == "plan_usage":
                pools[name] = from_plan_usage(doc, now, max_age_s, name=name, history=reader.history(name, entry))
            elif adapter == "api_budget":
                pools[name] = from_api_budget(doc, now, max_age_s, name=name)
            elif adapter == "self_hosted":
                pools[name] = from_self_hosted(doc, now, max_age_s, name=name)
            else:
                age = _num(entry.get("max_age_s")) or engine.SAMPLE_MAX_AGE_S
                pools[name] = from_engine_gauges(doc, now, age, name=name, slots=adm.slots_from_source(entry))
        except Exception as e:  # a broken reader or document is no reading, not a crash
            pools[name] = unreachable(name, kind, f"read failed: {type(e).__name__}")
    return pools


def read_json_file(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def load_admission(spec, session_id, read_allowance=None):
    """PoolAdmission per pool_sources entry. A controller-modelled pool with no readable
    allowance document gets allowance None (the ladder's static slots), never a guessed one.
    `read_allowance(path) -> dict | None` reads the entry's `allowance_path`."""
    out = {}
    for name, entry in (spec or {}).items():
        if not isinstance(entry, dict):
            continue
        path = entry.get("allowance_path")
        path = path if isinstance(path, str) and path else None
        allowance = None
        if path is not None and read_allowance is not None:
            try:
                doc = read_allowance(path)
            except Exception:
                doc = None
            allowance = doc if isinstance(doc, dict) else None
        limit = entry.get("operator_limit")
        out[name] = adm.PoolAdmission(
            controlled=path is not None or entry.get("adapter") in CONTROLLER_ADAPTERS,
            slots=adm.slots_from_source(entry),
            allowance=allowance,
            session_id=session_id,
            operator_limit=limit if isinstance(limit, int) and not isinstance(limit, bool) and limit >= 0 else None,
        )
    return out
