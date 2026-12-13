"""The console's bind rule: only loopback or this node's own tailnet address. `0.0.0.0`, a LAN
address, a public address or an unconfirmed tailnet-range address stops `rita console` with exit 2
before it listens, and nothing overrides that. On loopback, a foreign Host or Origin is refused."""
from console import Console, start_refused
from harness import FIXTURES

STUB = str(FIXTURES / "tailscale-stub/tailscale")
NO_TAILSCALE = {"RITA_TAILSCALE_CMD": "/nonexistent/tailscale"}
REFUSED = ["0.0.0.0:0", "192.168.0.10:0", "[::]:0", "203.0.113.7:0", "10.1.2.3:8765", "169.254.1.1:0", "[2001:db8::1]:0"]


def refused(t, *args, env):
    code, out, err = start_refused(t, *args, env=env)
    assert code == 2, f"{args} {env}: exit {code} (None means it started): {err}"
    assert "127.0.0.1" in err and "tailnet" in err, err
    assert "listening" not in out, out
    return err


def check(t, addresses):
    for addr in addresses:
        assert f"refusing to bind {addr}" in refused(t, "--bind", addr, env=NO_TAILSCALE)
        # A working tailscale does not make a LAN or public address acceptable.
        refused(t, "--bind", addr, "--allow-user", "alice@example.com", env={"RITA_TAILSCALE_CMD": STUB})
    assert not (t.operator_dir / "operator.token").exists(), "a refused bind creates nothing"


def run(t):
    check(t, REFUSED)
    # A tailnet-range address needs `tailscale ip` to say it is this node's.
    tailnet = ("--bind", "100.64.0.10:0", "--allow-user", "alice@example.com")
    assert "could not confirm" in refused(t, *tailnet, env=NO_TAILSCALE)
    for ips in ("down", "none", "100.64.0.11"):
        refused(t, *tailnet, env={"RITA_TAILSCALE_CMD": STUB, "STUB_TAILSCALE_IPS": ips})
    refused(t, "--bind", "localhost:0", env=NO_TAILSCALE)  # a name is not an address
    # Nothing overrides the rule.
    for name in ("RITA_ALLOW_PUBLIC", "RITA_INSECURE_BIND", "RITA_BIND_OVERRIDE", "RITA_CONSOLE_ALLOW_ANY_BIND"):
        refused(t, "--bind", "0.0.0.0:0", env=dict(NO_TAILSCALE, **{name: "1"}))
    for flag in ("--allow-public", "--insecure-bind", "--bind-override", "--force"):
        code, out, _ = start_refused(t, "--bind", "0.0.0.0:0", flag, env=NO_TAILSCALE)
        assert code == 2 and "listening" not in out, (flag, code)
    code, text = t.rita("console", "--help")
    assert code == 0 and not any(w in text.lower() for w in ("allow-public", "insecure", "override", "--force", "0.0.0.0")), text

    # With the stub confirming the address the rule passes. The address is not on an interface
    # here, so the operating system refuses instead: exit 1, never the rule's exit 2.
    code, out, err = start_refused(t, *tailnet, env={"RITA_TAILSCALE_CMD": STUB})
    assert code == 1 and "cannot listen on 100.64.0.10:0" in err and "refusing to bind" not in err, (code, err)
    # ... and with nobody allowed it does not start at all.
    code, _, err = start_refused(t, "--bind", "100.64.0.10:0", env={"RITA_TAILSCALE_CMD": STUB})
    assert code == 1 and "empty allowlist" in err, (code, err)

    # Loopback starts. Host and Origin are checked on every request.
    with Console(t, env=NO_TAILSCALE) as c:
        status, headers, text = c.request("GET", "/healthz")
        assert status == 200 and '"ok":true' in text and "default-src 'none'" in headers["Content-Security-Policy"]
        assert c.request("GET", "/activity")[0] == 200
        assert c.request("GET", "/activity", host="evil.example")[0] == 421
        assert c.request("GET", "/healthz", host=f"evil.example:{c.port}")[0] == 421
        t.profile(policy={"x.json": [{"id": "no-x", "tool": "^Bash$", "field": "command", "pattern": "\\bxx\\b",
                                      "decision": "deny", "grant": "x", "reason": "x"}]})
        assert t.bash("xx")["decision"] == "ask"
        gid = c.get_json("/api/v1/grants?status=pending")["grants"][0]["id"]
        # A page on another site posts with the operator's own token: refused, nothing recorded.
        for origin in ("http://evil.example", "null", f"http://127.0.0.1:{c.port + 1}"):
            status, _, _ = c.request("POST", f"/grants/{gid}/deny", "", {"Origin": origin, "X-Rita-Operator-Token": c.token()})
            assert status == 403, origin
        assert not any(r["decision"].startswith("grant_") for r in t.audit())
        # The same post from the console's own page goes through.
        assert c.operator_post(f"/grants/{gid}/deny", "", c.sign_in())[0] == 303
        assert any(r["decision"] == "grant_denied" for r in t.audit())


def red(t):
    # Treat a loopback address as one that must be refused: it starts, so the scenario must fail.
    check(t, ["127.0.0.1:0"])
