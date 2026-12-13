"""The stateless admission ladder for one paid spawn.

Reads an allowance (one dict, written by a capacity controller; None when there is none) and
resolves precedence, highest first:

  1. a window at 100%           -> deny            (beats everything)
  2. explicit operator override -> its slot limit  (beats backstops and the allowance)
  3. backstops from the raw reading, independent of any controller:
       band 'exhausted'      -> deny sheddable classes
       severity not normal   -> stop sheddable classes; standard at >= 97%
  4. the controller allowance for this session
  5. the static default slots

Decision: {action: admit|defer|downgrade|offload|deny, rung, source, reason, paid_slots}.
The controller that writes allowances is not part of this plugin; with allowance None the ladder
runs on static slots, and the caller's reason says so.
"""

SHEDDABLE = ("sheddable_plus", "sheddable")
CLASSES = ("critical", "standard", "sheddable_plus", "sheddable")
ACTIONS = ("admit", "defer", "downgrade", "offload", "deny")
STANDARD_STOP_PCT = 97.0


def _d(action, source, reason, rung=0, slots=None):
    return {"action": action, "source": source, "reason": reason, "rung": rung, "paid_slots": slots}


def _fits(in_flight, weight, slots):
    return slots is not None and in_flight + weight <= slots


def admit(request, allowance, backstop, override, default_slots):
    """request: {session_id, session_class, in_flight_weight, weight, downgrade_ok, offload_ok,
    offload_headroom (free|busy|saturated|unknown)}.
    backstop: {max_used_pct, band, severity_normal}, all REQUIRED: a missing backstop input is a
    caller bug (KeyError), not "all clear". override: an explicit per-session slot limit or None."""
    cls = request.get("session_class")
    cls = cls if cls in CLASSES else "standard"
    w = float(request.get("weight") or 1.0)
    inflight = float(request.get("in_flight_weight") or 0.0)
    used = float(backstop["max_used_pct"])
    severity_normal = bool(backstop["severity_normal"])
    band = backstop["band"]

    if not used < 100.0:  # also true for NaN: an unreadable figure is not room
        return _d("deny", "backstop", f"a window is at {used:g}%", 4, 0)
    if override is not None:
        if _fits(inflight, w, override):
            return _d("admit", "override", "operator override", 0, override)
        return _d("deny", "override", f"over the override limit {override}", 0, override)
    if band == "exhausted" and cls in SHEDDABLE:
        return _d("deny", "backstop", "band exhausted: sheddable stopped", 4, 0)
    if not severity_normal:
        if cls in SHEDDABLE or (cls == "standard" and used >= STANDARD_STOP_PCT):
            return _d("deny", "backstop", "usage severity raised", 4, 0)

    sess = ((allowance or {}).get("levels") or {}).get("sessions") or {}
    entry = sess.get(request.get("session_id"))
    if entry is None:
        if _fits(inflight, w, default_slots):
            return _d("admit", "default", "no allowance for this session", 0, default_slots)
        return _d("deny", "default", f"over the default limit {default_slots}", 0, default_slots)

    rung = int(allowance.get("rung") or 0)
    slots = int(entry.get("paid_slots") or 0)
    src = "allowance"
    if cls in (entry.get("defer") or []):
        return _d("defer", src, f"class {cls} deferred at rung {rung}", rung, slots)
    route = entry.get("route_class") or "keep"
    if not _fits(inflight, w, slots):
        if route == "offload" and request.get("offload_ok"):
            if request.get("offload_headroom") in ("free", "busy"):
                return _d("offload", src, "over paid slots: offload", rung, slots)
            return _d("defer", src, "over paid slots; offload target saturated", rung, slots)
        return _d("deny", src, f"over paid slots {slots}", rung, slots)
    if route == "downgrade" and request.get("downgrade_ok"):
        return _d("downgrade", src, f"rung {rung}: downgrade", rung, slots)
    if route == "offload" and request.get("offload_ok"):
        if request.get("offload_headroom") in ("free", "busy"):
            return _d("offload", src, f"rung {rung}: offload", rung, slots)
        # Saturated target: offload is not a valid rung; admit on paid slots.
    return _d("admit", src, "within allowance", rung, slots)
