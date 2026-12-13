"""Availability registry: a failure at an engine is written once, read before every dispatch,
and expires by itself.

This is the LATCH input, and only that. It answers "is this engine known to be out?":

    no record, expired record, unreadable record  ->  "up" = not known to be out

"up" is NOT capacity. Whether an engine has room is the capacity reading (pools.py), and
route.py requires both. A corrupt record cannot park an engine (it reads as up, with a warning),
and it cannot grant room either, because the latch never grants room.

Record, one per engine (engine ids are opaque strings the deployment defines):

    {"schema": 1, "engine": "<id>", "state": "limited" | "degraded",
     "until": epoch, "retry_after": epoch, "cause": "usage_limit|auth|outage|timeout_burst|capacity",
     "source": "<writer>", "observed_at": epoch, "evidence": "<=200 chars"}

- Nothing writes "up": a clear deletes the record.
- `limited` is filtered out of routing until `until`. `degraded` stays eligible, ranked last.
- The reader clamps `until` to observed_at + MAX_LATCH_S, so a mis-parsed reset time cannot park
  an engine. A writer with no reset time writes a short TTL, never an indefinite latch.
- After `retry_after` a limited engine is half-open: one canary dispatch may be claimed; its
  success clears the latch.

Storage is behind a four-method interface (get, put, delete, keys). Writes are read-merge-write
with no lock: the merge rule makes concurrent writers converge on the longer limit.
"""
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone

SCHEMA = 1
STATES = ("limited", "degraded")
CAUSES = ("usage_limit", "auth", "outage", "timeout_burst", "capacity")
MAX_LATCH_S = 7 * 86400.0
DEFAULT_TTL_S = 1800.0  # a writer that cannot parse a reset time
CANARY_AFTER_S = 3600.0  # half-open time for a limited engine
MAX_GAP_S = 900.0  # degraded re-check; also the gap between canary claims
EVIDENCE_MAX = 200
SKEW_S = 60.0
BURST_FAILURES = 3
BURST_WINDOW_S = 600.0

_LATCH = "latch/"
_FAIL = "fail/"


class MemoryStore:
    """The fake store, and the reference for the interface a real one implements."""

    def __init__(self):
        self.data = {}
        self.reads = 0

    def get(self, key):
        self.reads += 1
        return self.data.get(key)

    def put(self, key, value):
        self.data[key] = value

    def delete(self, key):
        self.data.pop(key, None)

    def keys(self, prefix=""):
        return sorted(k for k in self.data if k.startswith(prefix))


@dataclass(frozen=True)
class Status:
    """What the latch says about one engine at one instant."""

    engine: str
    state: str = "up"  # up | limited | degraded
    until: float | None = None
    retry_after: float | None = None
    cause: str = ""
    source: str = ""
    canary_due: bool = False
    warning: str = ""


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def clean_evidence(text):
    """One line, at most EVIDENCE_MAX characters. Callers must never pass argv or env content."""
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or "")).strip()
    return text[:EVIDENCE_MAX]


def parse(raw, engine, now):
    """A validated record, or ValueError. Applies the MAX_LATCH clamp."""
    if not isinstance(raw, dict):
        raise ValueError("record is not an object")
    if raw.get("schema") != SCHEMA:
        raise ValueError(f"schema is {raw.get('schema')!r}, not {SCHEMA}")
    if raw.get("engine") != engine:
        raise ValueError("engine id does not match its key")
    if raw.get("state") not in STATES:
        raise ValueError(f"state {raw.get('state')!r}")
    for key in ("until", "retry_after", "observed_at"):
        if not _finite(raw.get(key)):
            raise ValueError(f"{key} is not a finite number")
    if raw["observed_at"] > now + SKEW_S:
        raise ValueError("observed_at is in the future")
    if raw.get("cause") not in CAUSES:
        raise ValueError(f"cause {raw.get('cause')!r}")
    rec = dict(raw)
    rec["until"] = min(float(raw["until"]), float(raw["observed_at"]) + MAX_LATCH_S)
    rec["source"] = str(raw.get("source") or "")
    rec["evidence"] = clean_evidence(raw.get("evidence"))
    return rec


def merge(existing, new):
    """The record to keep when `new` arrives over a live `existing` (both validated).

    Last writer wins on observed_at, with two exceptions that keep a limit from being lost:
    a limited record is never replaced by a shorter limited from a different source (the longer
    `until` is kept), and a degraded write never replaces a live limited record."""
    if existing is None:
        return new
    if new["observed_at"] < existing["observed_at"]:
        return existing
    if existing["state"] == "limited":
        if new["state"] == "degraded":
            return existing
        if new["source"] != existing["source"] and new["until"] < existing["until"]:
            return dict(new, until=existing["until"])
    return new


class Registry:
    def __init__(self, store, clock=time.time, warn=None):
        self.store = store
        self.clock = clock
        self.warn = warn or (lambda message: None)

    # -- reading ---------------------------------------------------------------------------

    def _live(self, engine, now):
        """(record or None, warning). Expired and unreadable records are None."""
        try:
            raw = self.store.get(_LATCH + engine)
        except Exception as e:  # an unreadable store must not freeze an engine
            warning = f"latch for {engine!r} unreadable ({type(e).__name__}): treated as not latched"
            self.warn(warning)
            return None, warning
        if raw is None:
            return None, ""
        try:
            rec = parse(raw, engine, now)
        except ValueError as e:
            warning = f"latch for {engine!r} malformed ({e}): treated as not latched"
            self.warn(warning)
            return None, warning
        if now >= rec["until"]:
            return None, ""
        return rec, ""

    def status(self, engine, now=None):
        now = self.clock() if now is None else now
        rec, warning = self._live(engine, now)
        if rec is None:
            return Status(engine=engine, warning=warning)
        claimed = rec.get("canary_claimed_at")
        canary_due = (
            rec["state"] == "limited"
            and now >= rec["retry_after"]
            and (not _finite(claimed) or now - claimed >= MAX_GAP_S)
        )
        return Status(
            engine=engine,
            state=rec["state"],
            until=rec["until"],
            retry_after=rec["retry_after"],
            cause=rec["cause"],
            source=rec["source"],
            canary_due=canary_due,
        )

    def snapshot(self, engines, now=None):
        now = self.clock() if now is None else now
        return {engine: self.status(engine, now) for engine in engines}

    def records(self, now=None):
        """Every live record, for the operator's status view."""
        now = self.clock() if now is None else now
        out = []
        for key in self.store.keys(_LATCH):
            rec, _ = self._live(key[len(_LATCH):], now)
            if rec is not None:
                out.append(rec)
        return out

    # -- writing ---------------------------------------------------------------------------

    def set(self, engine, state, cause, source, until=None, retry_after=None, evidence=""):
        """Write a latch. Returns the record now stored (after the merge rule)."""
        if not isinstance(engine, str) or not engine:
            raise ValueError("engine must be a non-empty string")
        if state not in STATES:
            raise ValueError(f"state must be one of {STATES}; nothing writes 'up', use clear()")
        if cause not in CAUSES:
            raise ValueError(f"cause must be one of {CAUSES}")
        now = self.clock()
        if not _finite(until) or until <= now:
            # No reset time, or one already past (a mis-parse): a short TTL, never indefinite.
            until = now + (DEFAULT_TTL_S if state == "limited" else MAX_GAP_S)
        until = min(float(until), now + MAX_LATCH_S)
        if not _finite(retry_after):
            retry_after = now + (CANARY_AFTER_S if state == "limited" else MAX_GAP_S)
        new = {
            "schema": SCHEMA,
            "engine": engine,
            "state": state,
            "until": until,
            "retry_after": min(float(retry_after), until),
            "cause": cause,
            "source": str(source or ""),
            "observed_at": now,
            "evidence": clean_evidence(evidence),
        }
        existing, _ = self._live(engine, now)
        kept = merge(existing, new)
        self.store.put(_LATCH + engine, kept)
        return kept

    def clear(self, engine):
        """Operator or poller clear: the record is deleted. True when there was a live one."""
        live, _ = self._live(engine, self.clock())
        self.store.delete(_LATCH + engine)
        self.store.delete(_FAIL + engine)
        return live is not None

    def claim_canary(self, engine):
        """Take the one half-open canary slot. True at most once per MAX_GAP_S."""
        now = self.clock()
        rec, _ = self._live(engine, now)
        if rec is None or not self.status(engine, now).canary_due:
            return False
        self.store.put(_LATCH + engine, dict(rec, canary_claimed_at=now))
        return True

    def note_success(self, engine, canary=False):
        """A dispatch succeeded. Clears `degraded`, and `limited` only when this was its canary."""
        now = self.clock()
        self.store.delete(_FAIL + engine)
        rec, _ = self._live(engine, now)
        if rec is None:
            return False
        if rec["state"] == "degraded" or canary:
            self.store.delete(_LATCH + engine)
            return True
        return False

    def note_failure(self, engine, source, evidence=""):
        """A dispatch failed for no recognised reason. BURST_FAILURES of them inside
        BURST_WINDOW_S mark the engine degraded (timeout_burst). Returns the record, or None."""
        now = self.clock()
        try:
            seen = self.store.get(_FAIL + engine)
        except Exception:
            seen = None
        seen = [t for t in seen if _finite(t) and now - BURST_WINDOW_S < t <= now] if isinstance(seen, list) else []
        seen.append(now)
        self.store.put(_FAIL + engine, seen)
        if len(seen) < BURST_FAILURES:
            return None
        return self.set(engine, "degraded", "timeout_burst", source, evidence=evidence)

    def earliest_recovery(self, engines, now=None):
        """The soonest time any of these latched engines comes back, or None."""
        now = self.clock() if now is None else now
        times = [s.until for s in self.snapshot(engines, now).values() if s.state == "limited" and s.until]
        return min(times) if times else None


# -- detection ------------------------------------------------------------------------------


def _reset_time(kind, text, now):
    try:
        if kind == "seconds":
            return now + float(text)
        if kind == "epoch":
            return float(text)
        if kind == "iso":
            t = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
            return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None
    return None


def detect(error_tail, signatures, now):
    """Match an engine's error tail against its signature table.

    signatures: [{"pattern": regex, "cause": one of CAUSES, "reset": "seconds"|"epoch"|"iso"}],
    where the regex may carry a named group `reset`. Returns {"cause", "until", "evidence"} for
    the first match, else None. The registry never guesses from a bare exit code: no matching
    text means no latch. `until` is None when no reset time parsed (set() then writes a short TTL).
    """
    if not isinstance(error_tail, str) or not error_tail.strip():
        return None
    for sig in signatures or []:
        if not isinstance(sig, dict) or sig.get("cause") not in CAUSES:
            continue
        try:
            m = re.search(sig.get("pattern") or r"(?!)", error_tail)
        except re.error:
            continue
        if not m:
            continue
        reset = m.groupdict().get("reset")
        until = _reset_time(sig.get("reset"), reset, now) if reset else None
        return {"cause": sig["cause"], "until": until, "evidence": clean_evidence(m.group(0))}
    return None
