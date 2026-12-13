"""`rita share` opens its draft pull request through the forge plugin, not its own loopback
client: after the push, the share plugin invokes `forge.list_prs` and `forge.open_pr` through the
daemon (each its own audit row), and the forge plugin (here `kind = "fake"`; Gitea and GitHub over
HTTPS in use) opens a draft. A second share finds the open pull request and opens nothing. The
share plugin never sees a forge token and nothing merges."""
import json
import os
import pathlib
import subprocess

from fakeforge import FakeForge

ROOT = pathlib.Path(__file__).resolve().parents[4]
GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
           "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@localhost",
           "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@localhost"}
REPO = "example/rita"
BRANCH = "findings/personal/send-schema-questions-to-the-no-model-lookup"


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True, env=GIT_ENV).stdout.strip()


def upstream(t):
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
    return bare, fork


def check(t, forge_enabled):
    bare, fork = upstream(t)
    forge = FakeForge(t.dir / "forge.json")
    forge.call("add_repo", repo=REPO)
    forge.call("push", repo=REPO, branch="main", sha="1" * 40, diff="", files=[])
    # The fake forge does not watch the bare remote: it learns the findings branch here, as a real
    # forge would see the push.
    forge.call("push", repo=REPO, branch=BRANCH, sha="2" * 40, diff="", files=[])
    enable = '"learn", "share", "forge"' if forge_enabled else '"learn", "share"'
    t.profile(f'''[plugins]
enable = [{enable}]
[switches]
learn = "enforce"
share = "enforce"
{'forge = "enforce"' if forge_enabled else ''}
[config.learn]
profile = "personal"
scorer_command = ["python3", "{ROOT / "plugins/learn/tests/fake_scorer.py"}"]
[config.share]
forge_plugin = "forge"
forge_repo = "{REPO}"
[config.forge]
{forge.config()}''')

    # A session whose lesson the learn plugin turns into an accepted proposal at session end.
    t.session = "session-one"
    agent = t.agent({"work": [{"tool": "remember", "input": {"lesson": "Send schema questions to the no-model lookup. The lookup answers them."}}]})
    agent.turn("do the work [scenario:work]")
    agent.end()

    code, out = t.rita("share", "--repo", str(fork))
    assert code == 0, out
    assert "draft pull request opened: #1" in out, out
    assert git(bare, "rev-parse", "--verify", BRANCH)
    opened = [c for c in forge.log() if c["op"] == "open_pr"]
    assert len(opened) == 1 and opened[0]["ok"], forge.log()
    pr = forge.call("pr", repo=REPO, n=1)
    assert (pr["draft"], pr["head_ref"], pr["base_ref"]) == (True, BRANCH, "main"), pr
    rows = t.audit()
    tools = [r["tool"] for r in rows if r["event"] == "invoke"]
    assert "share.share" in tools and "forge.list_prs" in tools and "forge.open_pr" in tools, tools
    assert not any(r["decision"] == "secret_revealed" and r["plugin"] == "share" for r in rows), "share read a forge token"

    # Again: the open pull request is found; nothing new is opened.
    code, out = t.rita("share", "--repo", str(fork))
    assert code == 0 and "reused: #1" in out, out
    assert len([c for c in forge.log() if c["op"] == "open_pr"]) == 1
    assert not [c for c in forge.log() if c["op"] == "merge"], "a merge was attempted"


def run(t):
    check(t, forge_enabled=True)


def red(t):
    # The forge plugin not enabled: the branch is pushed and share stops there (exit 6).
    check(t, forge_enabled=False)
