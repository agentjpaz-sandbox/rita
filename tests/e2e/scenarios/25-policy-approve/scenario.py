"""The operator applies a pending policy change: in the console with the operator token, or with
`rita policy approve` in their terminal. Either way it is audited. A rejected change stays
unapplied."""
from console import Console
from policy_change import CURL, WGET, decisions, denies, pending, save, start


def check(t, token_ok):
    start(t)
    save(t, [WGET])
    change = pending(t)
    assert denies(t, "curl")
    with Console(t) as c:
        token = c.token() if token_ok else "0" * 64
        status, _, text = c.request("POST", f"/api/v1/policy/{change['id']}/approve", "{}", {"X-Rita-Operator-Token": token})
        assert status == 200, (status, text)
        assert not denies(t, "curl"), "an approved change is in force"
        assert denies(t, "wget")
        assert pending(t) is None and t.inspect()["held"] is None
        approved = [r for r in t.audit() if r["decision"] == "policy_approved"]
        assert len(approved) == 1 and change["id"] in approved[0]["reason"] and "console" in approved[0]["reason"], approved
        assert "removed: rule no-curl" in approved[0]["detail"], approved[0]

        # In the browser: sign in, see the diff and the buttons, reject.
        save(t, [])
        second = pending(t)
        cookie = c.sign_in()
        page = c.request("GET", "/policy", headers={"Cookie": cookie})[2]
        assert f'action="/policy/{second["id"]}/approve"' in page and "removed: rule no-wget" in page
        assert c.operator_post(f"/policy/{second['id']}/reject", "", cookie)[0] == 303
        assert pending(t)["status"] == "rejected" and denies(t, "wget"), "a rejected change is not applied"
        assert c.operator_post(f"/policy/{second['id']}/approve", "", cookie)[0] == 409, "rejected is final"
        assert "policy_rejected" in decisions(t) and denies(t, "wget")

    # From the operator's terminal: a new change (the same edit saved over a different starting point).
    save(t, [WGET, CURL])
    assert pending(t) is None and denies(t, "curl"), "re-adding a rule tightens and needs nobody"
    save(t, [CURL])
    third = pending(t)
    code, out = t.operator("policy", "pending")
    assert code == 0 and "removed: rule no-wget" in out and third["id"] in out, out
    code, out = t.operator("policy", "approve", third["id"])
    assert code == 0 and "approved and applied" in out, out
    assert not denies(t, "wget") and denies(t, "curl") and pending(t) is None
    assert decisions(t).count("policy_approved") == 2


def run(t):
    check(t, token_ok=True)


def red(t):
    # Seeded failure: the approval carries a token that is not the operator's.
    check(t, token_ok=False)
