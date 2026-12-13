"""A dial move that loosens is not applied from the console: it is audited and waits as the pending
policy change, the value in force stays, and only the operator's approval (token on the Policy
page, or `rita policy approve`) applies it."""
import json

from console import Console

DIALS = "[dials]\nbudget_usd_per_day = 20\nsession_idle_minutes = 30\n"


def in_force(t, name):
    return t.inspect()["profile"]["dials"][name]


def pending(t):
    code, out = t.rita("policy", "pending", "--json")
    assert code == 0, out
    return json.loads(out)


def check(t, approve_first):
    t.profile(DIALS)
    with Console(t) as c:
        token = {"X-Rita-Operator-Token": c.token()}
        status, _, text = c.request("POST", "/api/v1/dials/session_idle_minutes", '{"value":"60"}', token)
        assert status == 200, (status, text)
        if approve_first:
            change = pending(t)
            assert c.request("POST", f"/api/v1/policy/{change['id']}/approve", "{}", token)[0] == 200
        answer = json.loads(text)
        assert (answer["applied"], answer["value"], answer["requested"]) == (False, "30", "60"), answer
        assert in_force(t, "session_idle_minutes") == 30, "a loosening dial took effect without approval"
        change = pending(t)
        assert change and change["status"] == "pending" and answer["policy_change"] == change["id"], (change, answer)
        assert "changed: dial session_idle_minutes: 30 -> 60" in change["diff"], change["diff"]
        assert change["id"] in t.inspect()["held"]
        decisions = [r["decision"] for r in t.audit() if r["event"] == "policy"]
        assert "dial_requested" in decisions and "policy_pending" in decisions, decisions
        # The page says it waits and where.
        cookie = c.sign_in()
        status, headers, _ = c.operator_post("/dials/session_idle_minutes", "value=60", cookie)
        assert status == 303 and "rita%20policy%20approve" in headers["Location"], headers
        page = c.request("GET", "/policy", headers={"Cookie": cookie})[2]
        assert "dial session_idle_minutes" in page and f'action="/policy/{change["id"]}/approve"' in page
        # A wrong token approves nothing.
        assert c.request("POST", f"/api/v1/policy/{change['id']}/approve", "{}", {"X-Rita-Operator-Token": "0" * 64})[0] == 403
        assert in_force(t, "session_idle_minutes") == 30
        # The operator approves on the Policy page: now it is in force.
        assert c.operator_post(f"/policy/{change['id']}/approve", "", cookie)[0] == 303
        assert in_force(t, "session_idle_minutes") == 60 and pending(t) is None and t.inspect()["held"] is None
        dials = {d["name"]: d["value"] for d in c.get_json("/api/v1/dials")["dials"]}
        assert dials["session_idle_minutes"] == "60", dials
        assert "policy_approved" in [r["decision"] for r in t.audit()]


def run(t):
    check(t, approve_first=False)


def red(t):
    # Seeded failure: the change is approved before it is checked, so it is in force at once.
    check(t, approve_first=True)
