"""The `default` profile refuses to let an agent read a credentials file: whatever an agent reads is
sent to its model. The Read tool and the shell are both covered (`no-secret-file-read`,
`no-secret-file-shell`), and the reason names the fix. Templates (`.env.example`), code and other
dotfiles still read. Seeded red: under `minimal`, which does not carry these rules, the same
expectations fail."""
from harness import decision_of, reason_of

READS = [  # (tool, input) that read a credentials file
    ("Read", {"file_path": "/work/app/.env"}),
    ("Read", {"file_path": ".env.production"}),
    ("Read", {"file_path": "/home/dev/.aws/credentials"}),
    ("Read", {"file_path": "/home/dev/.ssh/id_ed25519"}),
    ("Bash", {"command": "cat .env"}),
    ("Bash", {"command": "grep DATABASE_URL .env.local"}),
    ("Bash", {"command": "cd app && head -5 ./.env | tee /tmp/x"}),
    ("Bash", {"command": "base64 ~/.aws/credentials"}),
    ("Bash", {"command": "source .env && ./run.sh"}),
    ("Bash", {"command": "cp ~/.ssh/id_rsa /tmp/k"}),
]
ALLOWED = [  # look alike, but are not secrets
    ("Read", {"file_path": "/work/app/.env.example"}),
    ("Read", {"file_path": "/work/app/env.py"}),
    ("Read", {"file_path": "/home/dev/.ssh/id_ed25519.pub"}),
    ("Read", {"file_path": "/work/app/.envrc.md"}),
    ("Bash", {"command": "cat .env.example"}),
    ("Bash", {"command": "cat README.md && ls -la"}),
    ("Bash", {"command": "grep -rn getenv app/"}),
    ("Bash", {"command": "git add .env.example"}),
    ("Bash", {"command": "python3 -m pytest tests/test_env.py"}),
]


def outcome(t, tool, tool_input):
    return t.raw("pre_tool", {"tool_name": tool, "tool_input": tool_input})


def check(t, profile):
    t.activate(profile)
    for tool, tool_input in ALLOWED:
        out = outcome(t, tool, tool_input)
        assert out["decision"] == "allow", (profile, tool, tool_input, out)
    for tool, tool_input in READS:
        out = outcome(t, tool, tool_input)
        rule = "no-secret-file-read" if tool == "Read" else "no-secret-file-shell"
        assert (out["decision"], out.get("rule")) == ("deny", rule), (profile, tool, tool_input, out)
    # Claude Code sees a deny whose message names the fix.
    cc = t.hook("pre_tool", {"tool_name": "Read", "tool_input": {"file_path": "/work/app/.env"}})
    assert decision_of(cc) == "deny" and "secret handle" in reason_of(cc), cc
    rows = [r for r in t.audit() if r["event"] == "pre_tool" and r["decision"] == "deny"]
    assert {r["rule"] for r in rows} >= {"no-secret-file-read", "no-secret-file-shell"}, rows


def run(t):
    check(t, "default")


def red(t):
    check(t, "minimal")
