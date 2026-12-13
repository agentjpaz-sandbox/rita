"""A headless agent's model alias binds to a model. `on-call` names `alias:triage`; with the
claude backend (a fake `claude` here), the profile's `[aliases] triage = ...` is the `--model` the
run gets, and `--model` on `rita agent start` still wins. An unbound alias does not start a
model-backed run on the CLI's own default: the run is recorded crashed, with the fix, and `claude`
never runs. Seeded red: with the binding taken away, the bound run is not what the checks expect."""
import json
import sys

from agent_runs import FIX, finished, start, wait_for

FAKE_CLAUDE = r'''#!{python}
import json, sys
with open({log!r}, "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
out = {{"findings": [{{"summary": "checkout 5xx on main", "evidence": ["sig-2"], "severity": "critical"}}], "proposals": []}}
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
                  "total_cost_usd": 0.01, "usage": {{"input_tokens": 10, "output_tokens": 5}}, "structured_output": out}}))
'''


def fake_claude(t):
    log = t.workspace / "claude-argv.jsonl"
    path = t.workspace / "claude"
    path.write_text(FAKE_CLAUDE.format(python=sys.executable, log=str(log)))
    path.chmod(0o755)
    return path, log


def models(log):
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return [c[c.index("--model") + 1] if "--model" in c else None for c in calls]


def launch(t, claude, *extra):
    """Start on-call on the fake claude, wait for its next finished run, stop it."""
    before = len(finished(t, "on-call"))
    start(t, "on-call", "--backend", "claude", "--claude-bin", claude, "--every", "1s", "--backoff", "1s",
          "--input", f"signals={FIX / 'signals-error-spike.json'}", "--input", f"infra={FIX / 'infra-targets.json'}", *extra)
    run = wait_for("a finished run", lambda: finished(t, "on-call")[before:])[0]
    assert t.rita("agent", "stop", "on-call")[0] == 0
    return run


def check(t, aliases):
    claude, log = fake_claude(t)
    # Unbound: no run on a default model.
    t.profile("")
    run = launch(t, claude)
    assert run["outcome"] == "crashed" and 'model alias "triage" is not bound' in run["reason"], run
    assert "Fix: add triage =" in run["reason"] and "--model" in run["reason"], run
    assert models(log) == [], "claude never ran"
    # Bound by the profile: the run gets the bound model.
    t.profile(aliases)
    run = launch(t, claude)
    assert run["outcome"] == "completed" and models(log) == ["e2e-model-mid"], (run, models(log))
    # The operator's --model wins; an alias given there is bound too.
    launch(t, claude, "--model", "e2e-model-pinned")
    launch(t, claude, "--model", "alias:triage")
    assert models(log)[1:] == ["e2e-model-pinned", "e2e-model-mid"], models(log)


def run(t):
    check(t, '[aliases]\ntriage = "e2e-model-mid"\n')


def red(t):
    check(t, "")
