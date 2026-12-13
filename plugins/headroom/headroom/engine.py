"""Engine headroom from serving gauges: free | busy | saturated | unknown. Pure.

The sample is {running, waiting, kv_pct?, sampled_at}, written by a deployment's probe. This
module never fetches anything, and the alias-to-engine map and slot counts arrive as arguments
(config), not at import time.
"""
import math

SAMPLE_MAX_AGE_S = 60.0
KV_SATURATED = 0.9
SKEW_S = 60.0


def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def headroom_of(sample, now, slots=None, max_age_s=SAMPLE_MAX_AGE_S):
    """`unknown` when there is no usable sample or it is old; `saturated` when anything waits,
    the KV cache is at 90% or more, or running reached the slot count; `free` at zero running."""
    if not isinstance(sample, dict):
        return "unknown"
    at, running, waiting = _num(sample.get("sampled_at")), _num(sample.get("running")), _num(sample.get("waiting"))
    if at is None or running is None or waiting is None:
        return "unknown"
    if now - at > max_age_s or at > now + SKEW_S:
        return "unknown"
    kv = _num(sample.get("kv_pct"))
    if waiting > 0 or (kv is not None and kv >= KV_SATURATED) or (slots is not None and running >= slots):
        return "saturated"
    return "free" if running == 0 else "busy"
