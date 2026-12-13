"""A dial moved in the console is a policy edit. Lowering a budget only tightens: it is audited and
applies at once, with the operator token and no approval. Without the token nothing moves, and under
`minimal` (its profile rule `no-console-write`) the agent's own shell cannot reach the write route."""
from console import Console

DIALS = "[dials]\nbudget_usd_per_day = 20\nsession_idle_minutes = 30\n"


def in_force(t, name):
    return t.inspect()["profile"]["dials"][name]


def check(t, value):
    t.profile(DIALS)
    with Console(t) as c:
        path = "/api/v1/dials/budget_usd_per_day"
        dials = {d["name"]: d for d in c.get_json("/api/v1/dials")["dials"]}
        assert dials["budget_usd_per_day"]["value"] == "20" and dials["budget_usd_per_day"]["console_may_change"], dials

        # Not the operator: refused by the server and, for the agent's shell under `minimal`, by its
        # profile rule. With no profile that rule is absent and only the server refuses.
        for headers in ({}, {"X-Rita-Operator-Token": "0" * 64}, {"Cookie": "rita_op=guess", "Origin": c.origin}):
            status, _, text = c.request("POST", path, '{"value":"10"}', headers)
            assert status == 403 and "operator token" in text, (headers, status, text)
        out = t.bash(f"curl -d value=10 http://{c.host}/dials/budget_usd_per_day")
        if t.mode == "minimal":
            assert (out["decision"], out["rule"], out["layer"]) == ("deny", "no-console-write", "profile"), out
        else:
            assert out["decision"] == "allow", out
        assert in_force(t, "budget_usd_per_day") == 20 and not [r for r in t.audit() if r["decision"] == "dial_requested"]

        # The operator signs in and lowers it on the page: it applies at once.
        cookie = c.sign_in()
        page = c.request("GET", "/dials", headers={"Cookie": cookie})[2]
        assert 'action="/dials/budget_usd_per_day"' in page, "the signed-in page offers the control"
        status, headers, _ = c.operator_post("/dials/budget_usd_per_day", f"value={value}", cookie)
        assert status == 303 and "Applied" in headers["Location"].replace("%20", " "), (status, headers)
        assert in_force(t, "budget_usd_per_day") == 10, "a tightening dial did not apply at once"
        assert t.inspect()["spend"]["budget_usd_per_day"] == 10 and t.inspect()["held"] is None
        code, out = t.rita("policy", "pending", "--json")
        assert code == 0 and out.strip() == "null", out
        rows = [r for r in t.audit() if r["event"] == "policy"]
        asked = [r for r in rows if r["decision"] == "dial_requested"]
        assert len(asked) == 1 and "budget_usd_per_day" in asked[0]["reason"] and "operator" in asked[0]["reason"], asked
        applied = [r for r in rows if r["decision"] == "policy_applied" and r["seq"] > asked[0]["seq"]]
        assert applied and "dial budget_usd_per_day" in applied[-1]["detail"], rows
        # Raising it back from the console is refused, however it is asked.
        status, _, text = c.request("POST", path, '{"value":"20"}', {"X-Rita-Operator-Token": c.token()})
        assert status == 403 and "never raised" in text, (status, text)
        assert in_force(t, "budget_usd_per_day") == 10
        assert t.rita("audit", "verify")[0] == 0


def run(t):
    check(t, "10")


def red(t):
    # Seeded failure: the operator tries to raise the budget instead. That is refused, so nothing applies.
    check(t, "40")
