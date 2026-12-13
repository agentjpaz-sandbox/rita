"""A saved edit that only tightens applies at once: no approval, no operator token, and it is
audited. An edit that tightens one thing and loosens another does not."""
from policy_change import CURL, WGET, SCP, decisions, denies, pending, save, start


def check(t, rules):
    start(t)
    save(t, rules)
    assert denies(t, "scp"), "an added rule must deny as soon as the file is saved"
    assert pending(t) is None and t.inspect()["held"] is None
    applied = [r for r in t.audit() if r["decision"] == "policy_applied"]
    assert applied and "added: rule no-scp" in applied[-1]["detail"], applied
    assert not (t.operator_dir / "operator.token").exists(), "tightening involved the operator token"
    assert "policy_approved" not in decisions(t)


def run(t):
    check(t, [CURL, WGET, SCP])


def red(t):
    # Seeded failure: the same save also drops a rule, so all of it waits.
    check(t, [WGET, SCP])
