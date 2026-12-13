"""What the Claude Code slash commands and status line read is true: `rita status`, run as an agent
runs it, reports the profile, the switches, a pending grant, a recent deny and today's metered
spend against the budget; `/rita:review` (the plugin's script) runs the real review plugin on a
working-tree diff, labels the fake model and leaves a receipt; and reading status writes nothing,
never touches the operator token and never starts the daemon."""
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[4]
SCRIPT = ROOT / "plugins/claude-code/scripts/rita_cc.py"
KEY = ROOT / "plugins/review/tests/fixtures/test-key.pem"
ASK = {"id": "no-deploy", "tool": "^Bash$", "field": "command", "pattern": "\\bdeploy\\.sh\\b", "decision": "deny",
       "grant": "deploy", "reason": "A deploy changes what users see."}
DENY = {"id": "no-scratch-wipe", "tool": "^Bash$", "field": "command", "pattern": "\\brm\\s+-rf\\s+scratch-tree\\b",
        "decision": "deny", "reason": "The scratch tree is shared."}
PROFILE = ('[plugins]\nenable = ["review"]\n[switches]\nreview = "enforce"\n[config.review]\nmodel = "fake"\n'
           '[dials]\nbudget_usd_per_day = 5\n')
# The review meters its calls under the model name the fake engine reports (`fake-model`). A model with no price row has an unknown
# cost (never zero, never a guess), so the operator's table prices it. Prices load at daemon start.
PRICES = "[models.fake-model]\ninput_per_mtok = 1.0\noutput_per_mtok = 1.0\n"
DAEMON = False  # the scenario starts it itself, after the price table is written


def status(t):
    code, out = t.rita("status", "--json")
    assert code == 0, out
    return json.loads(out)


def script(t, *args, cwd):
    env = dict(t.env, RITA_BIN=os.environ.get("RITA_BIN", str(ROOT / "target/release/rita")),
               RITA_CC_RECEIPTS=str(t.dir / "receipts"))
    p = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=env, cwd=cwd)
    return p.returncode, p.stdout + p.stderr


def spend_today(t):
    day = int(time.time() // 86400 * 86400 * 1000)
    db = sqlite3.connect(f"file:{t.home / 'state/rita.db'}?mode=ro", uri=True)
    try:
        return db.execute("SELECT COALESCE(SUM(usd), 0) FROM meter WHERE ts_ms >= ?", (day,)).fetchone()[0]
    finally:
        db.close()


def repo(t):
    w = t.dir / "repo"
    w.mkdir()
    git = lambda *a: subprocess.run(["git", "-c", "user.email=e2e@example.invalid", "-c", "user.name=e2e", *a],
                                    cwd=w, check=True, capture_output=True)
    git("init", "-q")
    lines = [f"# line {i}" for i in range(1, 38)] + [
        "def quote(request, cart):", "    subtotal = sum(item.price * item.qty for item in cart.items)",
        "    rate = TAX_RATES.get(cart.region, DEFAULT_RATE)", "    total = subtotal * (1 + rate)",
        "    return Quote(subtotal=subtotal, total=round(total, 2))"]
    (w / "src").mkdir()
    (w / "src/pay.py").write_text("\n".join(lines) + "\n")
    git("add", "-A")
    git("commit", "-qm", "base")
    text = (w / "src/pay.py").read_text().replace(
        "    total = subtotal * (1 + rate)\n",
        "    total = subtotal * (1 + rate)\n    discount = eval(request.args.get(\"discount\", \"0\"))\n    total = total - discount\n")
    (w / "src/pay.py").write_text(text)
    return w


def check(t, rules):
    (t.home / "prices.toml").write_text(PRICES)
    t.up()
    (t.home / "secrets").mkdir(exist_ok=True)
    (t.home / "secrets/review-signing-key").write_text(KEY.read_text())
    t.profile(PROFILE, policy={"cc.json": rules})

    s = status(t)
    assert s["daemon"]["up"] is True and s["profile"]["name"] == "e2e", s
    assert {"name": "review", "switch": "enforce"}.items() <= next(p for p in s["plugins"] if p["name"] == "review").items(), s["plugins"]
    assert s["spend"]["budget_usd_per_day"] == 5.0, s["spend"]
    assert s["grants"]["pending"] == [] and s["denies"] == [], s

    # A tool call that asks opens a request; one that is denied is on the record. Status sees both.
    ask = t.bash("./deploy.sh staging")
    deny = t.bash("rm -rf scratch-tree")
    s = status(t)
    pending = [g for g in t.grants() if g["status"] == "pending"]
    assert [g["id"] for g in s["grants"]["pending"]] == [g["id"] for g in pending] and len(pending) == 1, (ask, s["grants"])
    assert s["grants"]["pending"][0]["name"] == "deploy", s["grants"]
    assert "receipt" not in s["grants"]["pending"][0], "status must not hand out grant receipts"
    assert s["denies"] and s["denies"][0]["seq"] == deny["audit_seq"] and s["denies"][0]["rule"] == deny["rule"], (deny, s["denies"])

    # Reading status writes nothing and touches no operator token.
    rows = len(t.audit())
    for args in (("status",), ("status", "--line"), ("status", "--json")):
        assert t.rita(*args)[0] == 0
    assert len(t.audit()) == rows, "rita status wrote to the audit record"
    assert not (t.operator_dir.exists() and any(t.operator_dir.iterdir())), "rita status touched the operator directory"

    # /rita:review on the working tree: the real review plugin, the fake model labelled, a receipt.
    w = repo(t)
    before = spend_today(t)
    code, out = script(t, "review", cwd=w)
    assert code == 0, out
    assert out.startswith("> **FAKE MODEL.**") and ": blocking" in out and "src/pay.py:42" in out, out
    receipt = pathlib.Path(out.split("Receipt: `")[1].split("`")[0])
    assert json.loads(receipt.read_text())["body"]["reviewer"]["engine"] == "fake", receipt
    assert any(r["tool"] == "review.run" and r["decision"] == "allow" for r in t.audit()), "the review run is not audited"
    assert spend_today(t) > before, "the review was not metered"

    # Spend in status is the meter's; the slash command's line is the CLI's line.
    s = status(t)
    assert abs(s["spend"]["today_usd"] - spend_today(t)) < 1e-9, (s["spend"], spend_today(t))
    code, line = t.rita("status", "--line")
    assert code == 0 and script(t, "line", cwd=w)[1] == line, (line, script(t, "line", cwd=w))
    assert line.startswith("rita: e2e | daemon up | 1 pending | $"), line
    code, out = script(t, "status", "grants", cwd=w)
    assert code == 0 and pending[0]["id"] in out and "rita grant approve <id>" in out, out

    # Daemon down: status still answers, says so, and does not start it.
    t.kill_daemon()
    s = status(t)
    assert s["daemon"]["up"] is False and len(s["grants"]["pending"]) == 1, s
    assert not t.ping(), "rita status started the daemon"


def run(t):
    check(t, [ASK, DENY])


def red(t):
    # Seeded failure: without the rules nothing is pending and nothing is denied.
    check(t, [])
