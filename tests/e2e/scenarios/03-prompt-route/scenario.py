"""Prompt to route: a router plugin's decision/v1 record comes back on the prompt. The route is a
hint and fails open: a router that crashes, stalls or answers nonsense never holds up the prompt."""
import time

ROUTER = '[plugins]\nenable = ["fake-router"]\n[switches]\nfake-router = "{switch}"\n'


def check(t, switch):
    t.profile(ROUTER.format(switch=switch))
    out = t.raw("prompt", {"prompt": "rename this variable"})
    route = out.get("route")
    assert out["decision"] == "allow" and route, out
    assert route["v"] == 1 and isinstance(route["v"], int), route
    assert (route["route"], route["kind"], route["layer"]) == ("fast", "build", "rule"), route
    assert isinstance(route["ms"], (int, float)) and route["alternatives"] == ["deep"], route
    assert any("route=fast" in c for c in out["context"]), out
    long = t.raw("prompt", {"prompt": "word " * 60})
    assert long["route"]["route"] == "deep", long
    row = next(r for r in t.audit() if r["seq"] == out["audit_seq"])
    assert '"route":"fast"' in row["detail"], row

    # The same through the agent's hook: the model gets the prompt, with the hint as context.
    agent = t.agent({})
    step = agent.turn("add a test")[0]
    assert step["decision"] == "allow" and "route=fast" in step["context"], step
    assert len(agent.model.arrivals) == 1

    # Fails open, three ways. None of them blocks, none leaves a stale route behind.
    for tag, why, limit in (("crash", "crashed", 1.0), ("slow", "missed its deadline", 1.0), ("bad", "not decision/v1", 1.0)):
        started = time.perf_counter()
        failed = t.raw("prompt", {"prompt": f"anything [router:{tag}]"})
        took = time.perf_counter() - started
        assert failed["decision"] == "allow" and "route" not in failed, (tag, failed)
        assert took < limit, f"a {tag} router held the prompt for {took:.2f}s"
        detail = next(r for r in t.audit() if r["seq"] == failed["audit_seq"])["detail"]
        assert why in detail, (tag, detail)
    # The router is restarted after a crash or a stall, with no operator step.
    assert t.raw("prompt", {"prompt": "and again"})["route"]["route"] == "fast"


def run(t):
    check(t, "enforce")
    # Shadow: the router runs and its answer is recorded, but not applied.
    t.profile(ROUTER.format(switch="shadow"))
    out = t.raw("prompt", {"prompt": "rename this variable"})
    assert out["decision"] == "allow" and "route" not in out and not out.get("context"), out
    assert any(r["decision"] == "shadow_route" for r in t.audit()), "the shadow route was not recorded"
    # Off: it does not run at all.
    t.profile(ROUTER.format(switch="off"))
    calls = lambda: sum(p["measured"]["calls"] for p in t.inspect()["plugins"] if p["name"] == "fake-router")
    before = calls()
    assert "route" not in t.raw("prompt", {"prompt": "rename this variable"})
    assert calls() == before


def red(t):
    check(t, "off")
