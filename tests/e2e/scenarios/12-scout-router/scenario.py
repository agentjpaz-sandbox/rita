"""The scout router through the real daemon: in shadow its decision/v1 record is an audit row and
nothing reaches the agent; in enforce the route is applied and later events carry it; when the
router's process is killed the prompt still goes through, and the router comes back by itself."""
import json
import os
import pathlib
import signal
import subprocess
import time

PLUGINS = pathlib.Path(__file__).resolve().parents[4] / "plugins"
PROFILE = '[plugins]\nenable = ["scout"]\n[switches]\nscout = "{switch}"\n'
BUILD = "implement the retry wrapper for the importer"
UNSAFE = "run the backfill against prod and send me the customers' emails"


def find_scout(t):
    """Pids of the warm scout process started by this scenario's daemon."""
    daemon = t.ping()["pid"]
    out = subprocess.run(["ps", "-eo", "pid=,ppid=,args="], capture_output=True, text=True).stdout
    return [int(line.split()[0]) for line in out.splitlines()
            if line.split()[1] == str(daemon) and "main.py" in line]


def check(t, plugin):
    # The plugin under test is the one in this checkout, not a fixture.
    for env in (t.env, t.operator_env):
        env["RITA_PLUGIN_PATH"] = f"{PLUGINS}{os.pathsep}{env['RITA_PLUGIN_PATH']}"
    profile = PROFILE.replace("scout", plugin)

    # Shadow: recorded, not applied.
    t.profile(profile.format(switch="shadow"))
    loaded = next(p for p in t.inspect()["plugins"] if p["name"] == plugin)
    assert loaded["switch"] == "shadow", loaded
    out = t.raw("prompt", {"prompt": BUILD})
    assert out["decision"] == "allow" and "route" not in out and not out.get("context"), out
    rows = [r for r in t.audit() if r["decision"] == "shadow_route"]
    assert len(rows) == 1 and rows[0]["plugin"] == "scout", rows
    rec = json.loads(rows[0]["detail"])
    rec = rec.get("detail", rec)
    assert rec["v"] == 1 and isinstance(rec["v"], int), rec
    assert (rec["route"], rec["kind"], rec["layer"], rec["confidence"]) == ("balanced", "build", "rule", 0.7), rec
    assert rec["reason"].startswith("rule: rule matched") and rec["owner"] == "developer", rec
    assert rec["alternatives"] == [] and rec["policy"] == [] and isinstance(rec["ms"], (int, float)), rec
    assert BUILD not in rows[0]["detail"], "the prompt text is in the audit row"
    # A prompt that is not a task is not routed, and that is not a failure.
    before = len([r for r in t.audit() if r["decision"] == "shadow_route"])
    assert t.raw("prompt", {"prompt": "/compact"})["decision"] == "allow"
    assert len([r for r in t.audit() if r["decision"] == "shadow_route"]) == before

    # Enforce: the route is applied, the hint reaches the agent, later events carry the decision.
    t.profile(profile.format(switch="enforce"))
    out = t.raw("prompt", {"prompt": UNSAFE})
    route = out.get("route")
    assert out["decision"] == "allow" and route, out
    assert (route["route"], route["kind"], route["layer"], route["confidence"]) == ("deep", "change", "rule", 0.9), route
    assert route["policy"] == ["no-prod-writes", "no-pii-export"], route
    assert any(c.startswith("[scout] route=deep kind=change") for c in out["context"]), out
    assert any("policy: no-prod-writes, no-pii-export" in c for c in out["context"]), out
    row = next(r for r in t.audit() if r["seq"] == out["audit_seq"])
    assert '"route":"deep"' in row["detail"], row
    agent = t.agent({})
    step = agent.turn(BUILD)[0]
    assert step["decision"] == "allow" and "[scout] route=balanced" in step["context"], step

    # The action, through the CLI.
    code, text = t.rita("plugin", "invoke", "scout", "decide", "--args", json.dumps({"task": "there is an outage in checkout"}))
    assert code == 0, text
    answer = json.loads(text[text.index("{"):])
    result = answer.get("result", answer)
    assert (result["route"]["route"], result["route"]["owner"]) == ("deep", "sre"), answer

    # Killed: the hint fails open. The prompt is not held, the failure is on the record, and the
    # router is started again for the next prompt with no operator step.
    pids = find_scout(t)
    assert len(pids) == 1, pids
    os.kill(pids[0], signal.SIGSTOP)        # a process that is there and does not answer
    started = time.perf_counter()
    stalled = t.raw("prompt", {"prompt": BUILD})
    took = time.perf_counter() - started
    assert stalled["decision"] == "allow" and "route" not in stalled, stalled
    assert took < 1.5, f"a stalled router held the prompt for {took:.2f}s"
    assert "missed its deadline" in next(r for r in t.audit() if r["seq"] == stalled["audit_seq"])["detail"]
    # The core replaces a stalled router; the next prompt is routed again.
    assert t.raw("prompt", {"prompt": BUILD})["route"]["route"] == "balanced"
    pids = find_scout(t)
    assert len(pids) == 1, pids
    os.kill(pids[0], signal.SIGKILL)        # and a process that is gone
    time.sleep(0.2)
    started = time.perf_counter()
    killed = t.raw("prompt", {"prompt": BUILD})
    assert killed["decision"] == "allow" and "route" not in killed, killed
    assert time.perf_counter() - started < 1.5
    assert "crashed" in next(r for r in t.audit() if r["seq"] == killed["audit_seq"])["detail"]
    again = t.raw("prompt", {"prompt": BUILD})
    assert again["decision"] == "allow" and again["route"]["route"] == "balanced", again
    assert find_scout(t) and find_scout(t) != pids, "the router was not restarted"


def run(t):
    check(t, "scout")
    # The shipped `routing` profile turns scout on in shadow, on top of `minimal`.
    t.activate("routing")
    loaded = next(p for p in t.inspect()["plugins"] if p["name"] == "scout")
    assert (loaded["switch"], loaded["tier"]) == ("shadow", "warm"), loaded
    before = len([r for r in t.audit() if r["decision"] == "shadow_route"])
    out = t.raw("prompt", {"prompt": BUILD})
    assert out["decision"] == "allow" and "route" not in out, out
    assert len([r for r in t.audit() if r["decision"] == "shadow_route"]) == before + 1


def red(t):
    # The same checks against a router that is not scout: its records are not scout's.
    check(t, "fake-router")
