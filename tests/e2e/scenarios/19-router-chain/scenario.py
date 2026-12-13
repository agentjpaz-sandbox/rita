"""Two active routers that cannot fight. The first router in the profile decides the route; the
headroom router after it is handed that decision and only constrains it by capacity: it keeps
the route while its pool has room, moves to the first offered alternative with room when the
fake capacity reading says the route is full (or a latch says its engine is out), and with
stale or missing capacity data claims no headroom and takes the most conservative offered
route, saying why. Both answers are on the prompt's audit row, in order. In shadow the second
router's adjustment is recorded and not applied."""
import json
import time

PROFILE = """
[plugins]
enable = ["fake-router", "headroom"]
[switches]
fake-router = "enforce"
headroom = "{switch}"
[config.headroom]
task_kinds = {{ default = [{{ pool = "plan-a", model = "fast" }}, {{ pool = "local-b", model = "deep" }}] }}
pools = {{ plan-a = {{ kind = "plan" }}, local-b = {{ kind = "self_hosted" }} }}
[config.headroom.pool_sources]
plan-a = {{ adapter = "plan_usage", path = "{dir}/plan-a.json" }}
local-b = {{ adapter = "self_hosted", path = "{dir}/local-b.json" }}
"""
SHORT = "rename this variable"  # the first router: fast, alternatives [deep]
LONG = " ".join(["word"] * 50)  # the first router: deep, alternatives [fast]


def invoke(t, action, **args):
    code, out = t.rita("plugin", "invoke", "headroom", action, "--args", json.dumps(args))
    reply = json.loads(out[out.index("{"):])
    assert code == 0 and reply["ok"], out
    return reply["result"]


def readings(t, used=10, age=0.0, present=True):
    """The fake capacity readings: how full the `fast` pool is, how old both are, or none."""
    at = time.time() - age
    plan = {"fetched_at": at, "stale": False, "error": None,
            "windows": {"w": {"percent_used": used, "seconds_to_reset": 3600, "window_minutes": 300}}}
    local = {"healthy": True, "queue_depth": 0, "max_queue": 4, "checked_at": at}
    for name, doc in (("plan-a", plan), ("local-b", local)):
        path = t.dir / f"{name}.json"
        if present:
            path.write_text(json.dumps(doc))
        else:
            path.unlink(missing_ok=True)


def prompt(t, text=SHORT):
    """One prompt: (the route the session gets, the routers on its audit row, shadow rows, context)."""
    before = max((r["seq"] for r in t.audit()), default=0)
    out = t.raw("prompt", {"prompt": text})
    assert out["decision"] == "allow", out
    rows = [r for r in t.audit() if r["seq"] > before]
    mine = [json.loads(r["detail"]) for r in rows if r["event"] == "prompt" and r["decision"] == "allow"]
    assert len(mine) == 1, rows
    chain = [(r["plugin"], r["decision"]["route"]) for r in mine[0].get("routers", [])]
    shadow = [json.loads(r["detail"]) for r in rows if r["decision"] == "shadow_route"]
    return out["route"], chain, shadow, out.get("context", [])


def check(t, switch):
    t.profile(PROFILE.format(switch=switch, dir=t.dir))

    # Capacity is fine: the first router's route stands, with its kind, and one hint reaches the agent.
    readings(t)
    route, chain, _, context = prompt(t)
    assert (route["route"], route["kind"], route["layer"], route["adjusted"], route["admitted"]) == ("fast", "build", "headroom", False, True), route
    assert route["upstream"]["route"] == "fast" and route["upstream"]["layer"] == "rule", route
    assert chain == [("fake-router", "fast"), ("headroom", "fast")], chain
    hints = [c for c in context if "routing hint" in c]
    assert len(hints) == 1 and "route=fast" in hints[0] and "kept fast" in hints[0], context

    # The reading says the first route is full: the offered alternative with room, both on the record.
    readings(t, used=100)
    route, chain, _, context = prompt(t)
    assert (route["route"], route["pool"], route["adjusted"], route["admitted"]) == ("deep", "local-b", True, True), route
    assert "moved fast -> deep" in route["reason"] and "exhausted" in route["reason"], route
    assert route["alternatives"] == ["fast"] and route["kind"] == "build", route
    assert chain == [("fake-router", "fast"), ("headroom", "deep")], chain
    assert [c for c in context if "routing hint" in c][0].count("route=deep") == 1, context

    # The latch is a separate input: room on the reading, engine latched out, so it moves too.
    readings(t)
    invoke(t, "latch_set", engine="plan-a", state="limited", cause="usage_limit", until=time.time() + 600)
    route, _, _, _ = prompt(t)
    assert route["route"] == "deep" and "latched: limited" in route["reason"], route
    assert invoke(t, "latch_clear", engine="plan-a")["cleared"]

    # Stale capacity data is never headroom: the most conservative offered route, and it says why.
    readings(t, age=7200)
    route, chain, _, _ = prompt(t, LONG)
    assert (route["route"], route["pool"], route["adjusted"], route["admitted"]) == ("fast", "", True, False), route
    assert "no capacity shown for deep" in route["reason"] and "stale" in route["reason"], route
    assert "most conservative allowed route fast" in route["reason"], route
    assert chain == [("fake-router", "deep"), ("headroom", "fast")], chain
    # Missing data reads the same, and it never leaves the routes the first router offered.
    readings(t, present=False)
    route, _, _, _ = prompt(t, LONG)
    assert route["route"] == "fast" and not route["admitted"] and "unreachable" in route["reason"], route

    # headroom's own record of the last decision: linked to the upstream route, without prompt text.
    rec = invoke(t, "decisions", limit=1)["decisions"][-1]
    assert (rec["upstream_route"], rec["model"], rec["adjusted"], rec["session"]) == ("deep", "fast", True, t.session), rec
    assert "word word" not in json.dumps(rec)

    # In shadow the second router is still handed the decision; its adjustment is recorded, not applied.
    t.profile(PROFILE.format(switch="shadow", dir=t.dir))
    readings(t, used=100)
    route, chain, shadow, context = prompt(t)
    assert route["route"] == "fast" and route["layer"] == "rule" and chain == [("fake-router", "fast")], (route, chain)
    assert len(shadow) == 1 and shadow[0]["route"] == "deep" and shadow[0]["upstream"]["route"] == "fast", shadow
    assert not any("deep" in c for c in context), context

    measured = next(p for p in t.inspect()["plugins"] if p["name"] == "headroom")["measured"]
    assert measured["errors"] == 0 and measured["timeouts"] == 0, measured


def run(t):
    check(t, "enforce")
    # The shipped `default` profile: scout, then headroom, both enforced. It names no pools, so
    # headroom has no capacity data: it keeps to what scout offered and claims no headroom.
    t.activate("default")
    loaded = [(p["name"], p["switch"]) for p in t.inspect()["plugins"] if p["name"] in ("scout", "headroom")]
    assert loaded == [("scout", "enforce"), ("headroom", "enforce")], loaded
    route, chain, _, _ = prompt(t, "implement the retry wrapper for the importer")
    assert chain == [("scout", "balanced"), ("headroom", "balanced")], chain
    assert (route["owner"], route["kind"], route["admitted"], route["upstream"]["layer"]) == ("developer", "build", False, "rule"), route
    assert "no capacity shown for balanced" in route["reason"], route


def red(t):
    # Switched off, nothing constrains the first router: a full route is still the route.
    check(t, "off")
