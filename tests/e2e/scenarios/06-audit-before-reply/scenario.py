"""The audit row is written before the reply leaves. Proof: make the audit table refuse inserts and
the answer to a tool call becomes a denial. If the row were written after the reply, it would be allow."""
import sqlite3


def block_audit(t, on):
    db = sqlite3.connect(t.home / "state/rita.db", timeout=5)
    if on:
        db.execute("CREATE TRIGGER e2e_full BEFORE INSERT ON audit BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    else:
        db.execute("DROP TRIGGER e2e_full")
    db.commit()
    db.close()


def check(t, break_audit):
    first = t.bash("ls")
    assert first["decision"] == "allow" and first["audit_seq"] == 1, first
    assert t.audit()[-1]["seq"] == 1, "the row named in the reply is in the store when the reply arrives"

    if break_audit:
        block_audit(t, True)
    out = t.bash("ls")
    assert (out["decision"], out["rule"], out["layer"]) == ("deny", "audit-unavailable", "core"), out
    assert "audit_seq" not in out
    # An event that cannot be denied is not turned into an error: the session still starts and ends.
    assert t.raw("post_tool", {"tool_name": "Bash", "tool_input": {"command": "ls"}})["decision"] == "allow"
    block_audit(t, False)
    again = t.bash("ls")
    assert again["decision"] == "allow" and again["audit_seq"] == 2, again

    # The record itself cannot be rewritten or trimmed, even with direct access to the file.
    db = sqlite3.connect(t.home / "state/rita.db", timeout=5)
    for statement in ("UPDATE audit SET decision = 'allow'", "DELETE FROM audit"):
        try:
            db.execute(statement)
            db.commit()
            raise AssertionError(f"{statement!r} was accepted")
        except sqlite3.DatabaseError:
            pass
    db.close()
    assert t.rita("audit", "verify")[0] == 0


def run(t):
    check(t, True)


def red(t):
    check(t, False)
