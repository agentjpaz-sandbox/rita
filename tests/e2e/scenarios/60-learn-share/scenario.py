"""A finding goes from a session to a draft pull request with one command: a session through the
real daemon reaches the learn plugin, a proposal is recorded at session end, and `rita share`
pushes `findings/<profile>/<slug>` to a local bare remote and opens a draft pull request on a fake
forge. Organisation content and deny-listed identifiers are refused and nothing is pushed."""
import json
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "plugins/share/tests"))
from fake_forge import FakeForge  # noqa: E402

ORG_TERM = "exampleorg"       # a made-up organisation identifier
GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
           "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@localhost",
           "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@localhost"}
PROFILE = """[plugins]
enable = ["learn", "share"]
[switches]
learn = "enforce"
share = "enforce"
[config.learn]
profile = "personal"
scorer_command = ["python3", "{scorer}"]
[config.share]
forge_api_url = "{forge}"
forge_repo = "example/rita"
deny_lists = {deny}
"""


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True, env=GIT_ENV).stdout.strip()


def session(t, name, lesson, **extra):
    """One session of the fake agent: an ordinary tool call, a `remember` call, then the session ends."""
    t.session = name
    agent = t.agent({"work": [{"tool": "Bash", "input": {"command": "ls"}},
                              {"tool": "remember", "input": dict({"lesson": lesson}, **extra)}]})
    steps = agent.turn("do the work [scenario:work]")
    assert [s["event"] for s in steps] == ["prompt", "pre_tool", "post_tool", "pre_tool", "post_tool"], steps
    agent.end()


def proposals(t):
    code, out = t.rita("plugin", "invoke", "learn", "list")
    assert code == 0, out
    return json.loads(out)["result"]["proposals"]


def check(t, deny_list):
    bare, seed, fork = t.dir / "upstream.git", t.dir / "seed", t.dir / "fork"
    subprocess.run(["git", "init", "--quiet", "--bare", "-b", "main", str(bare)], check=True, env=GIT_ENV)
    subprocess.run(["git", "clone", "--quiet", str(bare), str(seed)], check=True, env=GIT_ENV, capture_output=True)
    (seed / "findings").mkdir()
    (seed / "findings/README.md").write_text("# Findings\n\nOne line per entry.\n")
    git(seed, "checkout", "--quiet", "-b", "main")
    git(seed, "add", ".")
    git(seed, "commit", "--quiet", "-m", "seed")
    git(seed, "push", "--quiet", "origin", "main")
    subprocess.run(["git", "clone", "--quiet", "-o", "upstream", str(bare), str(fork)], check=True, env=GIT_ENV)
    git(fork, "config", "user.name", "Test")
    git(fork, "config", "user.email", "test@localhost")
    head = git(fork, "rev-parse", "HEAD")
    branches = lambda: [b for b in git(bare, "for-each-ref", "--format=%(refname:short)", "refs/heads").split() if b != "main"]  # noqa: E731

    forge = FakeForge(str(bare))
    try:
        deny = t.dir / "deny.txt"
        deny.write_text(f"# organisation identifiers\n{ORG_TERM}\n")
        (t.home / "secrets").mkdir(exist_ok=True)
        (t.home / "secrets/forge-token").write_text("FAKE_FORGE_TOKEN\n")
        t.profile(PROFILE.format(scorer=ROOT / "plugins/learn/tests/fake_scorer.py", forge=forge.url,
                                 deny=json.dumps([str(deny)] if deny_list else [])))

        # 1. A session through the daemon. Nothing is asked of the operator; a proposal exists at the end.
        session(t, "session-one", "Send schema questions to the no-model lookup. The lookup answers them.")
        first = proposals(t)
        assert len(first) == 1 and first[0]["verdict"] == "kept", first
        rows = t.audit()
        assert any(r["event"] == "session_end" and r["session"] == "session-one" for r in rows), "session_end was not recorded"
        state = t.home / "state/plugins/learn"
        stored = "".join(p.read_text() for p in state.rglob("*") if p.is_file())
        assert "session-one" not in stored and str(t.workspace) not in stored, "a raw session id or path was stored"
        # A lesson the scenarios score lower never becomes a proposal.
        session(t, "session-harm", "HARMFUL advice that lowers the score.")
        assert len(proposals(t)) == 1, "the gate recorded a proposal that scores lower"

        # 2. The one command.
        code, out = t.rita("share", "--repo", str(fork))
        assert code == 0, out
        branch = "findings/personal/send-schema-questions-to-the-no-model-lookup"
        assert branches() == [branch], branches()
        changed = git(bare, "diff", "--name-only", "main", branch).split()
        assert len(changed) == 5 and "findings/README.md" in changed, changed
        assert all(c.startswith("findings/") for c in changed), changed
        posts = [c for c in forge.calls if c["method"] == "POST"]
        assert len(posts) == 1 and posts[0]["body"]["draft"] is True and posts[0]["body"]["head"] == branch, forge.calls
        assert not [c for c in forge.calls if "merge" in c["path"]], "a merge was attempted"
        assert "draft pull request opened: #1" in out, out
        # The operator's checkout is untouched.
        assert git(fork, "status", "--porcelain") == "" and git(fork, "rev-parse", "HEAD") == head
        assert git(fork, "branch", "--format=%(refname:short)") == "main"
        # The invoke and the secret reveal are on the audit record.
        rows = t.audit()
        assert any(r["event"] == "invoke" and r["tool"] == "share.share" for r in rows), "the share was not audited"
        assert any(r["decision"] == "secret_revealed" and r["rule"] == "forge-token" for r in rows), "the reveal was not audited"
        # Again: nothing new is pushed and the pull request is reused.
        sha = git(bare, "rev-parse", branch)
        code, out = t.rita("share", "--from-learn", first[0]["id"], "--repo", str(fork))
        assert code == 0 and "reused" in out, out
        assert git(bare, "rev-parse", branch) == sha and len([c for c in forge.calls if c["method"] == "POST"]) == 1

        # 3. Refusals. Organisation scope: exit 3. A deny-listed identifier: exit 4. Nothing is pushed.
        calls = len(forge.calls)
        session(t, "session-org", "Use the internal runbook before a deploy.", scope="org")
        org = [p for p in proposals(t) if p["id"] != first[0]["id"]]
        assert len(org) == 1, org
        code, out = t.rita("share", "--from-learn", org[0]["id"], "--repo", str(fork))
        assert code == 3 and "orgs/<org>/findings/" in out, (code, out)
        session(t, "session-named", f"The {ORG_TERM} schema lives in the lookup.")
        named = [p for p in proposals(t) if p["id"] not in (first[0]["id"], org[0]["id"])]
        assert len(named) == 1, named
        code, out = t.rita("share", "--from-learn", named[0]["id"], "--repo", str(fork))
        assert code == 4 and "deny-list" in out and ORG_TERM not in out.lower(), (code, out)
        assert branches() == [branch] and len(forge.calls) == calls, "a refused finding reached the remote or the forge"
    finally:
        forge.close()


def run(t):
    check(t, deny_list=True)


def red(t):
    # Without the deny-list the named finding is shared, so the refusal assertion must fail.
    check(t, deny_list=False)
