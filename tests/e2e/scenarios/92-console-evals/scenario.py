"""The Evals page reads what this instance produces: the scenario scores a plugin ships (the scout
rig's baseline), the improve history the learn plugin's gate records at session end (kept and
rejected candidates, with scores before and after), and graded plugin runs from the audit record.
It changes nothing, and names each part nothing produces."""
import pathlib

from console import Console

ROOT = pathlib.Path(__file__).resolve().parents[4]
PROFILE = f"""[plugins]
enable = ["learn"]
[switches]
learn = "enforce"
[config.learn]
profile = "personal"
scorer_command = ["python3", "{ROOT / 'plugins/learn/tests/fake_scorer.py'}"]
"""


def session(t, name, lesson):
    t.session = name
    agent = t.agent({"work": [{"tool": "remember", "input": {"lesson": lesson}}]})
    agent.turn("note it [scenario:work]")
    agent.end()


def check(t, learn_on):
    t.profile(PROFILE if learn_on else "")
    with Console(t) as c:
        empty = c.get_json("/api/v1/evals")
        assert empty["history"] == [] and any("No improve history" in m for m in empty["missing"]), empty
        session(t, "evals-one", "Send schema questions to the no-model lookup. The lookup answers them.")
        session(t, "evals-two", "HARMFUL advice that lowers the score.")

        e = c.get_json("/api/v1/evals")
        (rig,) = [s for s in e["suites"] if s["name"] == "scout scenario rig"]
        assert rig["total"] == 0.996 and len(rig["scenarios"]) == 7 and rig["model"].startswith("fake"), rig
        assert any(x["id"] == "jargon-two-terms" and x["failed_checks"] == ["route"] for x in rig["scenarios"])
        verdicts = sorted(h["verdict"] for h in e["history"])
        assert verdicts == ["kept", "rejected"], e["history"]
        (bad,) = [h for h in e["history"] if h["verdict"] == "rejected"]
        assert (bad["before"], bad["after"], bad["reason"]) == (0.8, 0.79, "the score is lower with the change"), bad
        assert bad["deltas"] == [{"scenario": "routes", "delta": -0.01}], bad
        assert not any("No improve history" in m for m in e["missing"])

        page = c.get("/evals")
        for want in ("scout scenario rig", "jargon-two-terms", "0.996", "kept", "rejected", "routes -0.010",
                     "Variant comparison", "not stored"):
            assert want in page, f"/evals: missing {want}"
        assert "<form" not in page and "<script" not in page
        assert c.request("POST", "/api/v1/evals", "{}", {"X-Rita-Operator-Token": c.token()})[0] == 404, "read-only"


def run(t):
    check(t, learn_on=True)


def red(t):
    # Seeded failure: the learn plugin is not enabled, so no candidate is ever scored.
    check(t, learn_on=False)
