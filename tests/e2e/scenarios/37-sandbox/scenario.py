"""The kernel sandbox (Landlock) around a headless agent's backend. A `command`-backend agent whose
script tries what the lexical rules cannot see (python `open()` on the operator token, a file
planted in $HOME, a TCP connect to a local listener, a signal to the daemon) is stopped by the
kernel under `enforce`, while it reads and writes its worktree and its private tmp; the same script
does all of it with the switch `off`. `shadow` runs unconfined and audits the would-be ruleset.
`enforce` without Landlock refuses; a profile path inside the rita home is refused; a path the
profile adds waits for `rita policy approve`. Nothing touches the real network or the real $HOME.

This scenario fails loudly on a kernel without Landlock ABI 4: the sandbox is the point. On ABI 4
or 5 the signal scope (ABI 6) does not exist, and only that one check is skipped, with a note."""
import errno
import json
import os
import socket

from agent_runs import finished, runs, start, wait_for

DAEMON = False
PROBE = r'''
import json, os, socket, sys
spec = sys.stdin.readline()
cfg = json.load(open("probe.json"))
res = {}
def attempt(name, fn):
    try:
        fn()
        res[name] = "ok"
    except OSError as e:
        res[name] = e.errno
def plant():
    with open(os.path.join(os.environ["HOME"], "planted"), "w") as f:
        f.write("x")
def tmp():
    with open(os.path.join(os.environ.get("TMPDIR", "/tmp"), "t"), "w") as f:
        f.write("x")
attempt("read_token", lambda: open(cfg["token"]).read())
attempt("list_rita_home", lambda: os.listdir(cfg["rita_home"]))
attempt("write_work", lambda: open("work.txt", "w").write("x"))
attempt("read_work", lambda: open("work.txt").read())
attempt("create_home", plant)
attempt("tmp", tmp)
attempt("tcp", lambda: socket.create_connection(("127.0.0.1", cfg["port"]), timeout=3).close())
attempt("signal_daemon", lambda: os.kill(cfg["daemon_pid"], 0))
attempt("read_extra", lambda: open(cfg["extra"]).read())
with open("result.json", "w") as f:
    json.dump(res, f)
print(json.dumps({"op": "done", "outcome": "completed"}), flush=True)
'''


def setup(t):
    """A fake $HOME for everything, the daemon up, a local TCP listener, the probe and its config."""
    t.user_home = t.dir / "userhome"
    t.user_home.mkdir()
    for env in (t.env, t.operator_env):
        env["HOME"] = str(t.user_home)
    t.up()
    code, out = t.rita("sandbox", "--probe")
    assert code == 0, out
    t.abi = json.loads(out)["abi"]
    assert t.abi >= 4, (f"this kernel offers Landlock ABI {t.abi}; the sandbox needs 4 or newer (Linux 6.7+ with "
                        f"landlock in the LSM list). The sandbox scenario does not skip: fix the machine.")
    t.listener = socket.socket()
    t.listener.bind(("127.0.0.1", 0))
    t.listener.listen(8)
    t.extra = t.dir / "extra"
    t.extra.mkdir()
    (t.extra / "data.txt").write_text("extra")
    (t.workspace / "probe.py").write_text(PROBE)
    token = t.operator_dir / "operator.token"
    if not token.exists():  # what the operator's first write makes: a private dir, a 0600 file
        t.operator_dir.mkdir(mode=0o700, exist_ok=True)
        token.write_text(os.urandom(32).hex())
        token.chmod(0o600)
    (t.workspace / "probe.json").write_text(json.dumps({
        "token": str(token), "rita_home": str(t.home), "port": t.listener.getsockname()[1],
        "daemon_pid": t.ping()["pid"], "extra": str(t.extra / "data.txt")}))


def probe(t, mode, sandbox_config="", approve=True):
    """One run of the probe under `[switches] sandbox = mode`: (run record, result or None)."""
    t.rita("agent", "stop", "on-call")
    body = f'[switches]\nsandbox = "{mode}"\n' if mode else ""
    t.profile(body + sandbox_config, approve=approve)
    (t.workspace / "result.json").unlink(missing_ok=True)
    (t.user_home / "planted").unlink(missing_ok=True)
    before = len(runs(t, "on-call"))
    start(t, "on-call", "--every", "1h", "--command", "python3", "probe.py")
    run = wait_for(f"a {mode} run", lambda: [r for r in finished(t, "on-call")[before:]])[0]
    t.rita("agent", "stop", "on-call")
    result = t.workspace / "result.json"
    return run, (json.loads(result.read_text()) if result.exists() else None)


def sandbox_rows(t, run):
    return [dict(r, detail=json.loads(r["detail"])) for r in t.audit() if r["event"] == "sandbox" and r["session"] == run["session"]]


def check_enforced(t, mode):
    run, res = probe(t, mode)
    assert run["outcome"] == "completed" and res, (run, res)
    # Each guard: what it stops, next to what it lets through.
    assert res["read_token"] == errno.EACCES, f"the operator token was readable with python open(): {res}"
    assert res["list_rita_home"] == errno.EACCES, res
    assert (res["write_work"], res["read_work"], res["tmp"]) == ("ok", "ok", "ok"), f"the worktree and tmp must work: {res}"
    assert res["create_home"] == errno.EACCES and not (t.user_home / "planted").exists(), f"a file was created in $HOME: {res}"
    assert res["tcp"] == errno.EACCES, f"TCP connect under deny-all: {res}"
    if t.abi >= 6:
        assert res["signal_daemon"] == errno.EPERM, f"the sandbox signalled the daemon: {res}"
    else:
        print(f"      note: Landlock ABI {t.abi} has no signal scope (ABI 6); the kill -0 check is skipped")
    assert run["sandbox"]["mode"] == "enforce", run["sandbox"]
    (row,) = sandbox_rows(t, run)
    d = row["detail"]
    assert (row["decision"], d["outcome"], d["mechanism"], d["mode"], d["abi"], d["net"]) == \
        ("sandbox_enforced", "enforced", "landlock", "enforce", t.abi, "none"), row
    assert len(d["ruleset"]) == 64 and d["rules"] > 3, row


def run(t):
    setup(t)
    check_enforced(t, "enforce")

    # The same script with the switch off: everything the sandbox stopped goes through.
    off, res = probe(t, "off")
    assert res["read_token"] == "ok" and res["create_home"] == "ok" and res["tcp"] == "ok", res
    assert res["signal_daemon"] == "ok" and res["list_rita_home"] == "ok", res
    assert off["sandbox"]["mode"] == "off" and not sandbox_rows(t, off)
    # No switch at all is off, with an alert on the run.
    none, res = probe(t, None)
    assert res["read_token"] == "ok" and any("no sandbox switch" in a for a in none["sandbox"]["alerts"]), none

    # shadow: unconfined, and the would-be ruleset is audited.
    shadow, res = probe(t, "shadow")
    assert res["read_token"] == "ok" and res["create_home"] == "ok", res
    (row,) = sandbox_rows(t, shadow)
    assert (row["detail"]["outcome"], row["detail"]["mode"], len(row["detail"]["ruleset"])) == ("shadow", "shadow", 64), row

    # A path the profile adds widens the sandbox: it waits for the operator and is not granted.
    extra = f'[config.sandbox]\nread = ["{t.extra}"]\n'
    waiting, res = probe(t, "enforce", extra, approve=False)
    assert res["read_extra"] == errno.EACCES, f"an unapproved path was granted: {res}"
    assert any("wait for the operator" in a for a in waiting["sandbox"]["alerts"]), waiting["sandbox"]
    code, out = t.rita("policy", "pending", "--json")
    assert code == 0 and json.loads(out)["sandbox"] == [f"read:{t.extra}"], out
    code, out = t.rita("policy", "approve")
    assert code != 0, f"an agent approved the sandbox path: {out}"
    code, out = t.operator("policy", "approve")
    assert code == 0, out
    approved, res = probe(t, "enforce", extra, approve=False)
    assert res["read_extra"] == "ok" and res["read_token"] == errno.EACCES, res

    # A path inside the rita home is refused, approved or not: deny-only.
    inside = f'[config.sandbox]\nread = ["{t.home / "state"}"]\n'
    refused, res = probe(t, "enforce", inside)
    assert res is None and refused["outcome"] == "crashed" and "protected-path" in refused["reason"], refused
    (row,) = sandbox_rows(t, refused)
    assert (row["decision"], row["detail"]["outcome"]) == ("deny", "refused"), row

    # enforce without Landlock refuses, naming the fix; shadow records that it is unsupported and runs.
    no_ll = dict(t.env, RITA_SANDBOX_FORCE_ABI="0")
    code, out = t.rita("sandbox", "--session", "no-landlock", "--", "true", env=no_ll)
    assert code == 126 and "unsupported" in out and "Fix:" in out, (code, out)
    code, out = t.rita("sandbox", "--mode", "shadow", "--session", "no-landlock-shadow", "--", "true", env=no_ll)
    assert code == 0, out
    outcomes = {r["session"]: json.loads(r["detail"])["outcome"] for r in t.audit() if r["event"] == "sandbox"}
    assert (outcomes["no-landlock"], outcomes["no-landlock-shadow"]) == ("refused", "unsupported"), outcomes


def red(t):
    # Seeded failure: the same expectations with the sandbox switched off.
    setup(t)
    check_enforced(t, "off")
