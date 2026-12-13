"""A fake forge for scenarios: pull requests, branches, commit statuses, comments and merges, kept in
one JSON file. No socket, no network.

    forge = FakeForge(t.dir / "forge.json")
    forge.seed_pr("acme/app", head="feature", head_sha="a" * 40, diff="...", files=["src/a.py"])
    forge.call("statuses", repo="acme/app", sha="a" * 40)
    forge.config()      # the lines a plugin's [config.<name>] section needs to use this forge

A plugin that links the forge crate (`gate`), or the `forge` plugin itself, uses the same file when
its config says `kind = "fake"` and `fake_state = "<this file>"`. Every operation of the forge trait
is a `call`; so are the seeding ones (`seed_pr`, `push`, `require`, `seed_status`, `seed_comment`,
`script` for faults, `log`). See plugins/forge/README.md.
"""
import json
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[3]
BIN = ROOT / "target/release/fake-forge"


class ForgeError(AssertionError):
    pass


class FakeForge:
    def __init__(self, state):
        self.state = pathlib.Path(state)

    def call(self, op, **args):
        """One operation. Returns its result; raises ForgeError with the forge's code and message."""
        p = subprocess.run([str(BIN), "--state", str(self.state)], input=json.dumps({"op": op, "args": args}) + "\n",
                           capture_output=True, text=True, timeout=10)
        assert p.returncode == 0 and p.stdout.strip(), f"fake-forge {op}: exit {p.returncode}: {p.stderr}"
        reply = json.loads(p.stdout)
        if "error" in reply:
            raise ForgeError(f"{op}: {reply['error']['code']}: {reply['error']['message']}")
        return reply["result"]

    def seed_pr(self, repo, head, head_sha, **more):
        """Open a pull request from branch `head` at `head_sha`. Optional: diff, files, draft, base, title."""
        return self.call("seed_pr", repo=repo, pr=dict(more, head=head, head_sha=head_sha))["number"]

    def statuses(self, repo, sha):
        return self.call("statuses", repo=repo, sha=sha)

    def log(self):
        """Every forge operation so far, in order: {op, repo, args, ok}."""
        return self.call("log")

    def config(self):
        return f'kind = "fake"\nfake_state = {json.dumps(str(self.state))}\n'
