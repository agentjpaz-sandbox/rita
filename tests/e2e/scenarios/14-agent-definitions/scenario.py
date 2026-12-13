"""Agent definitions through the real binary: `rita agent test` runs the shipped on-call watcher and
improvement advisor against the fake model, a definition that drifted fails its test and cannot be
started, `start`/`stop`/`list` keep a registry that outlives the daemon, and the same logic invoked
as a plugin action is audited. No model is called."""
import json
import pathlib
import shutil

SHIPPED = pathlib.Path(__file__).resolve().parents[4] / "agents"
PROFILE = '[plugins]\nenable = ["agents"]\n[switches]\nagents = "enforce"\n[config.agents]\nagents_dir = {dir}\n'


def check(t, drifted):
    agents = t.workspace / "agents"
    if not agents.exists():
        shutil.copytree(SHIPPED, agents)
    if drifted:
        # The definition drifted: pages now go somewhere nobody is watching.
        f = agents / "on-call.toml"
        f.write_text(f.read_text().replace('channel = "slack:#on-call"', 'channel = "slack:#random"'))
    env = dict(t.env, RITA_AGENTS_PATH=str(agents))

    code, out = t.rita("agent", "test", "on-call", env=env)
    assert code == 0 and "on-call: 6 passed, 0 failed, 0 stub" in out, out
    assert "a-metrics-only-degradation-pages-with-the-evidence-it-was-given" in out, out
    code, out = t.rita("agent", "test", "improvement-advisor", env=env)
    assert code == 0 and "improvement-advisor: 4 passed, 0 failed" in out, out
    assert t.rita("agent", "validate", env=env)[0] == 0

    # A scaffolded specialist inherits its parent's scenarios; its own stub is not a pass.
    code, out = t.rita("agent", "new", "billing-sre", "--from", "on-call", env=env)
    assert code == 0 and (agents / "billing-sre.toml").is_file(), out
    code, out = t.rita("agent", "test", "billing-sre", env=env)
    assert code == 0 and "6 passed, 0 failed, 1 stub (not counted as passes)" in out, out
    assert t.rita("agent", "new", "billing-sre", "--from", "on-call", env=env)[0] == 1, "new never overwrites"

    # start / list / stop: a registry on disk that the daemon's supervisor runs from (29-35 run agents).
    code, out = t.rita("agent", "start", "on-call", env=env)
    assert code == 0 and "registered" in out and "supervisor" in out, out
    t.kill_daemon()
    t.up()
    rows = {r["id"]: r for r in json.loads(t.rita("agent", "list", "--json", env=env)[1])}
    assert rows["on-call"]["state"] == "registered" and rows["improvement-advisor"]["state"] == "stopped", rows
    assert all(r["valid"] for r in rows.values()), rows

    # The same logic as a plugin action goes through the engine and is on the audit record.
    t.profile(PROFILE.format(dir=json.dumps(str(agents))))
    code, out = t.rita("plugin", "invoke", "agents", "test", "--args", '{"id": "on-call"}')
    reply = json.loads(out[out.index("{"):])
    assert code == 0 and reply["result"]["passed"] == 6, reply
    listed = json.loads(t.rita("plugin", "invoke", "agents", "list")[1])["result"]["agents"]
    assert {a["id"]: a["state"] for a in listed}["on-call"] == "registered", "the CLI and the plugin share one registry"
    code, out = t.rita("plugin", "invoke", "agents", "new", "--args", '{"id": "x", "agents_dir": "/tmp/elsewhere"}')
    assert code == 1 and "does not take" in out, out
    tools = [a["tool"] for a in t.audit() if a["event"] == "invoke"]
    assert tools.count("agents.test") == 1 and "agents.new" in tools, tools

    assert t.rita("agent", "stop", "on-call", env=env)[0] == 0
    assert t.rita("agent", "stop", "on-call", env=env)[0] == 1, "stopping what is not started is an error"

    # An invalid definition is never started.
    f = agents / "improvement-advisor.toml"
    f.write_text(f.read_text() + '\n[surprise]\nkey = 1\n')
    code, out = t.rita("agent", "start", "improvement-advisor", env=env)
    assert code == 1 and "invalid" in out, out
    assert t.rita("agent", "test", "improvement-advisor", env=env)[0] == 1


def run(t):
    check(t, drifted=False)


def red(t):
    check(t, drifted=True)
