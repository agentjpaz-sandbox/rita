"""One ledger: a model call a plugin reports to the core through the real daemon lands as a meter
row and shows in the meter plugin's `usage`. A call on a model with no price is recorded with no
cost (never zero) and makes the day's budget unknown, for the core and for the plugin alike, until
the price table gains its row. A ledger whose feeder has gone quiet answers over budget."""
import json
import os
import time

PROFILE = """
[plugins]
enable = ["model-caller", "meter"]
[switches]
model-caller = "enforce"
meter = "enforce"
[dials]
budget_usd_per_day = 5
[config.meter]
budget_usd_per_day = 5
"""
FEEDER = 'required_sources = ["feeder"]\nmax_spend_age_s = 1\n'


def invoke(t, action, **args):
    code, out = t.rita("plugin", "invoke", "meter", action, "--args", json.dumps(args))
    reply = json.loads(out[out.index("{"):])
    assert code == 0 and reply["ok"], out
    return reply["result"]


def restart(t):
    """Stop the daemon and start it again, once the old process is really gone: a daemon that is
    still exiting takes the new one's socket file with it."""
    pid = t.ping()["pid"]
    t.down()
    for _ in range(500):
        try:
            os.kill(pid, 0)
        except OSError:
            break
        time.sleep(0.01)
    t.up()


def check(t, tag):
    t.profile(PROFILE)
    assert t.bash(f"echo hello {tag}")["decision"] == "allow"

    # The core's record is in the ledger, attributed and priced once, by the core.
    usage = invoke(t, "usage", group_by=["plugin", "model", "purpose"])
    rows = [(g["plugin"], g["model"], g["purpose"], g["calls"], g["usd"]) for g in usage["groups"]]
    assert rows == [("model-caller", "fast", "e2e", 1, 1.0)], usage
    assert usage["core_sync"]["ingested"] == 1 and usage["totals"]["usd_complete"], usage
    assert invoke(t, "usage")["core_sync"]["ingested"] == 0, "the same core row was ingested twice"
    row = invoke(t, "rows", limit=1)["rows"][0]
    assert (row["call_id"], row["price_source"], row["session_id"]) == ("core:1", "core", t.session), row
    assert any(r["event"] == "invoke" and r.get("tool") == "meter.usage" for r in t.audit()), "the invoke was not audited"
    budget = invoke(t, "budget")
    assert (budget["over_budget"], budget["spent_usd"], budget["remaining_usd"]) == (False, 1.0, 4.0), budget

    # A plan login's list-price equivalent is shown beside the bill and never added to it.
    assert t.bash("echo [meter-plan:deep]")["decision"] == "allow"
    totals = invoke(t, "usage")["totals"]
    assert (totals["usd"], totals["equivalent_usd"]) == (1.0, 15.0), totals
    assert invoke(t, "budget")["spent_usd"] == 1.0
    assert t.inspect()["spend"]["today_usd"] == 1.0, "the core counted a list-price equivalent as spend"

    # Stale is over, not under: a feeder that was required and went quiet.
    t.profile(PROFILE + FEEDER)
    assert invoke(t, "budget")["reason"] == "spend_missing"
    invoke(t, "heartbeat", source="feeder")
    assert invoke(t, "budget")["reason"] == "ok"
    time.sleep(1.3)
    stale = invoke(t, "budget")
    assert (stale["over_budget"], stale["reason"], stale["spent_usd"]) == (True, "spend_stale", 1.0), stale
    t.profile(PROFILE)

    # An unknown model: recorded with no cost, flagged, and the budget is unknown everywhere.
    assert t.bash("echo [meter:mystery]")["decision"] == "allow"  # the call that makes the record
    blocked = t.bash("ls")
    assert (blocked["decision"], blocked["rule"]) == ("deny", "budget-unknown"), blocked
    assert "prices.toml" in blocked["reason"], blocked
    unknown = invoke(t, "budget")
    assert (unknown["over_budget"], unknown["reason"], unknown["unpriced_calls"]) == (True, "unpriced_calls", 1), unknown
    row = invoke(t, "rows", limit=1)["rows"][0]
    assert row["usd"] is None and row["flags"] == ["unknown_model"] and row["tokens_in_uncached"] == 1_000_000, row

    # Priced once the operator's table knows the model; nothing else unblocks it.
    (t.home / "prices.toml").write_text("[models.mystery]\ninput_per_mtok = 2.0\noutput_per_mtok = 2.0\n")
    restart(t)
    assert t.bash("ls")["decision"] == "allow"
    priced = invoke(t, "budget")
    assert (priced["over_budget"], priced["spent_usd"]) == (False, 3.0), priced
    row = invoke(t, "rows", limit=1)["rows"][0]
    assert (row["usd"], row["flags"]) == (2.0, ["repriced"]), row

    # And the cap still holds: a call that spends the rest stops the session.
    assert t.bash("echo [meter:balanced]")["decision"] == "allow"
    over = t.bash("ls")
    assert (over["decision"], over["rule"]) == ("deny", "over-budget"), over
    assert invoke(t, "budget")["reason"] == "over_budget"


def run(t):
    check(t, "[meter:fast]")


def red(t):
    # The same checks when the model call is never reported: nothing reaches the ledger.
    check(t, "")
