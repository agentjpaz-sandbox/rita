"""Helpers for the headless agent runner scenarios (29-35): start an agent with fixture inputs and
a fake model script, and read what its runs recorded. Everything goes through the real binary."""
import json
import pathlib
import time

ROOT = pathlib.Path(__file__).resolve().parents[3]
FIX = ROOT / "agents" / "fixtures"


def script(t, name, steps, usd_per_turn=0.01, **model):
    """Write a fake model script into the scenario's workspace and return its path."""
    lines = ["[model]", f"usd_per_turn = {usd_per_turn}"] + [f"{k} = {json.dumps(v)}" for k, v in model.items()]
    for step in steps:
        lines.append("[[step]]")
        for k, v in step.items():
            if isinstance(v, dict):
                v = "{ " + ", ".join(f"{a} = {json.dumps(b)}" for a, b in v.items()) + " }"
            else:
                v = json.dumps(v)
            lines.append(f"{k} = {v}")
    path = t.workspace / f"{name}.toml"
    path.write_text("\n".join(lines) + "\n")
    return path


def write_json(t, name, obj):
    path = t.workspace / name
    path.write_text(json.dumps(obj))
    return path


def start(t, agent, *args):
    code, out = t.rita("agent", "start", agent, *map(str, args))
    assert code == 0, out
    return out


def runs(t, agent):
    """Every run record, oldest first."""
    code, out = t.rita("agent", "runs", agent, "--json", "-n", "0")
    assert code == 0, out
    return list(reversed(json.loads(out)))


def finished(t, agent):
    return [r for r in runs(t, agent) if r["outcome"] != "running"]


def status(t, agent):
    code, out = t.rita("agent", "status", agent, "--json")
    assert code == 0, out
    return json.loads(out)


def wait_for(what, check, seconds=15.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        got = check()
        if got:
            return got
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}")
