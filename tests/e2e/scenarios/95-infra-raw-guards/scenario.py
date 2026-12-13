"""Raw infra commands are stopped where a provider exists. With `k3s`, `fly` and `compose` enabled,
their plugin-layer policy turns a raw `kubectl`, `fly` or `docker` write into an ask for the grant
`raw-<cli>`, and the reason points at the provider's verbs; reads pass. In Claude Code the ask is a
deny that says how to approve. The rules hold with the daemon down too (plugin policy is loaded in
the hook client's fallback). Seeded red: with no provider enabled, nothing is stopped."""
from harness import decision_of, reason_of

PROVIDERS = ("k3s", "fly", "compose")
WRITES = {
    "raw-kubectl-write": ("kubectl --context lab -n app apply -f web.yaml", "rita plugin invoke k3s plan"),
    "raw-fly-write": ("cd svc && fly deploy -a example-batch", "rita plugin invoke fly plan"),
    "raw-docker-write": ("env DOCKER_HOST=unix:///run/x.sock docker compose -p rita up -d", "rita deploy single"),
}
READS = ("kubectl -n app get pods", "fly status -a example-batch", "docker compose -p rita ps", "docker build -t web .")


def check(t, enabled):
    if enabled:
        t.profile("[plugins]\nenable = [%s]\n[switches]\n%s\n" % (
            ", ".join(f'"{p}"' for p in PROVIDERS), "\n".join(f'{p} = "enforce"' for p in PROVIDERS)))
    else:
        t.profile("")
    for rule, (command, verbs) in WRITES.items():
        out = t.bash(command)
        assert (out["decision"], out["rule"], out["layer"], out["grant"]) == ("ask", rule, "plugin", rule[:-6]), (command, out)
        assert verbs in out["reason"], out
        cc = t.hook("pre_tool", {"tool_name": "Bash", "tool_input": {"command": command}})
        assert decision_of(cc) == "deny" and verbs in reason_of(cc) and "rita grant approve" in reason_of(cc), cc
    for command in READS:
        assert t.bash(command)["decision"] == "allow", command
    rows = [r for r in t.audit() if r["event"] == "pre_tool" and r["rule"] in WRITES]
    assert {r["rule"] for r in rows} == set(WRITES) and {r["layer"] for r in rows} == {"plugin"}, rows
    # The daemon down: the hook client enforces plugin policy in its own process.
    t.kill_daemon()
    out = t.bash(WRITES["raw-kubectl-write"][0])
    assert (out["decision"], out["rule"], out["via"]) == ("ask", "raw-kubectl-write", "fallback"), out
    assert t.bash(READS[0])["decision"] == "allow"


def run(t):
    check(t, True)


def red(t):
    check(t, False)
