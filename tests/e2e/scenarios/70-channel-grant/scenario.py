"""A grant approved from a channel. A rule asks; the daemon makes a one-time code and sends the ask
through the slack plugin; a reply counts only from an allow-listed operator, on the ask, with the
code; the accepted answer records the grant as an operator approval does and the call goes through.

The Slack here is `plugins/slack/tests/fake_slack.py`, served on 127.0.0.1 by this process. No
real Slack call is made."""
import re
import sys
import time

import harness

sys.path[:0] = [str(harness.ROOT / "sdk/python"), str(harness.ROOT / "plugins/slack/tests")]
from fake_slack import FakeSlack  # noqa: E402
from rita_channel.testing import LoopbackServer  # noqa: E402

RULE = {"id": "no-deploy", "tool": "^Bash$", "field": "command", "pattern": "\\bdeploy\\.sh\\b", "decision": "deny",
        "grant": "deploy", "reason": "A deploy changes what users see."}
CALL = "./deploy.sh staging"
CHANNEL, OPERATOR, STRANGER = "C0123ABCD", "U0OPER001", "U0STRANGE"


def until(what, fn, seconds=20):
    deadline = time.time() + seconds
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def pending(t):
    return [g for g in t.grants() if g["status"] == "pending"]


def settle(fake, polls=3):
    """Wait until the daemon has polled the thread a few more times."""
    seen = lambda: sum(1 for c in fake.calls if c["path"].endswith("conversations.replies"))  # noqa: E731
    start = seen()
    until("the daemon to poll the channel", lambda: seen() >= start + polls)


def check(t, operators, switch="enforce", approvals="true"):
    fake = FakeSlack()
    (t.home / "secrets").mkdir(exist_ok=True)
    (t.home / "secrets" / "slack_bot").write_text(fake.token + "\n")
    with LoopbackServer(fake) as server:
        t.profile(f'''
[plugins]
enable = ["slack"]
[switches]
slack = "{switch}"
[config.slack]
channel = "{CHANNEL}"
operators = {operators!r}
api_url = "{server.url}/api"
approvals = {approvals}
poll_s = 0.2
'''.replace("'", '"'), policy={"deploy.json": [RULE]})
        ask = t.bash(CALL)
        assert (ask["decision"], ask["grant"]) == ("ask", "deploy"), ask
        (request,) = pending(t)

        # The ask reaches the channel with a code; nothing the agent's side can read carries it.
        post = until("the ask in the channel", lambda: next(iter(fake.bot_posts()), None))
        code = re.search(r"Code: (\S+)", post["text"]).group(1)
        assert request["id"] in post["text"] and "deploy" in post["text"], post
        visible = ask["reason"] + t.rita("grant", "list", "--all", "--json")[1] + t.rita("audit", "--json", "-n", "0")[1] \
            + t.rita("inspect", "--json")[1] + t.rita("channel")[1]
        assert code not in visible and code.replace("-", "") not in visible, "the code leaked to the agent's side"

        # Wrong sender, wrong code, right code outside the thread: still pending, still asking.
        fake.inject_reply(CHANNEL, post["id"], STRANGER, f"approve {code}")
        fake.inject_reply(CHANNEL, post["id"], OPERATOR, "approve AAAA-2222")
        fake.inject_message(CHANNEL, OPERATOR, f"approve {code}")
        settle(fake)
        assert [g["id"] for g in pending(t)] == [request["id"]], t.grants()
        assert t.bash(CALL)["decision"] == "ask"
        assert not any(r["decision"] == "grant_approved" for r in t.audit())

        # The operator's reply on the ask, with the code.
        reply = fake.inject_reply(CHANNEL, post["id"], OPERATOR, f"approve {code}")
        grant = until("the grant to be recorded", lambda: next((g for g in t.grants() if g["id"] == request["id"] and g["status"] == "active"), None), seconds=10)
        assert grant["decided_by"] == f"channel:slack:{OPERATOR}" and grant["receipt"], grant
        assert grant["session"] == t.session, "a channel approval covers the session that asked"
        assert 0 < grant["expires_ms"] - grant["decided_ms"] <= 8 * 3600 * 1000, grant
        row = next(r for r in t.audit() if r["decision"] == "grant_approved")
        assert (row["grant"], row["rule"], row["session"]) == ("deploy", "no-deploy", t.session), row
        assert all(v in row["detail"] for v in ("slack", OPERATOR, reply)), row
        granted = t.bash(CALL)
        assert (granted["decision"], granted["grant"]) == ("allow", "deploy"), granted
        assert t.bash(CALL, session="another-session")["decision"] == "ask"
        assert any(r["tool"] == "slack.channel.send" for r in t.audit()), "the send is on the record"
        assert code not in until("the edited ask", lambda: next(p["text"] for p in fake.bot_posts()) if code not in next(p["text"] for p in fake.bot_posts()) else None)

        # The same reply again, and a second ask's thread carrying the old code: nothing more is granted.
        t.hook("session_end", {"reason": "exit"})
        assert t.bash(CALL)["decision"] == "ask"
        (again,) = [g for g in pending(t) if g["session"] == t.session]
        second = until("the second ask", lambda: next((p for p in fake.bot_posts() if again["id"] in p["text"]), None))
        assert code not in second["text"], "each ask has its own code"
        fake.inject_reply(CHANNEL, second["id"], OPERATOR, f"approve {code}")
        fake.inject_reply(CHANNEL, post["id"], OPERATOR, f"approve {code}")
        settle(fake, polls=6)
        assert t.bash(CALL)["decision"] == "ask"
        assert [g["id"] for g in pending(t) if g["session"] == t.session] == [again["id"]]
        assert sum(1 for r in t.audit() if r["decision"] == "grant_approved") == 1
        assert fake.token not in t.rita("audit", "--json", "-n", "0")[1]


def run(t):
    check(t, [OPERATOR])


def red(t):
    # The operator is not on the allowlist: the same replies must not produce a grant.
    check(t, ["U0SOMEONE"])
