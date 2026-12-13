import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import tomllib
import unittest

HERE = pathlib.Path(__file__).resolve().parent
PLUGIN = HERE.parent
LEARN = PLUGIN.parent / "learn"
sys.path.insert(0, str(PLUGIN))
sys.path.insert(0, str(HERE))

from fake_forge import FakeForge  # noqa: E402
from rita_share import audit, finding, forge, share as share_mod  # noqa: E402

SECRET = "sk-" + "Zq9" * 9          # synthetic, key-shaped
ORG_TERM = "exampleorg"             # a made-up organisation identifier for the deny-list
ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
       "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@localhost", "GIT_COMMITTER_NAME": "Test",
       "GIT_COMMITTER_EMAIL": "test@localhost", "FAKE_TOKEN": "FAKE_FORGE_TOKEN"}


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True, env=ENV).stdout.strip()


def proposal(text="Send schema questions to the no-model lookup.", kind="lesson", change=None, scope="shared",
             profile="personal", verdict="kept", status="accepted", evidence=("run:5f2b9c0d1e3a4b6c",)):
    change = change or {"lessons.schema-lookup.text": text, "lessons.schema-lookup.status": "active"}
    body = json.dumps({"kind": kind, "change": change}, sort_keys=True)
    cand = {"schema": "candidate/v1", "id": hashlib.sha256(body.encode()).hexdigest()[:16], "kind": kind,
            "change": change, "why": "A lesson recorded during a session.", "evidence": list(evidence),
            "authority": "learn", "scope": scope, "profile": profile}
    decision = {"schema": "learn.decision/v1", "candidate": cand["id"], "kind": kind, "before": 0.8, "after": 0.8,
                "deltas": {}, "gate_scenarios_failed": [], "replay": "not_available", "verdict": verdict,
                "reason": "", "applies": "auto_after_gate"}
    return {"schema": "proposal/v1", "id": cand["id"], "created": "2026-12-12", "status": status,
            "candidate": cand, "decision": decision}


class Sandbox(unittest.TestCase):
    """A bare upstream, a fork checked out from it, and a fake forge. Nothing leaves the temp directory."""

    def setUp(self):
        self._env = dict(os.environ)
        os.environ.update(ENV)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self._env)))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = pathlib.Path(self.tmp.name)
        self.bare = t / "upstream.git"
        subprocess.run(["git", "init", "--quiet", "--bare", "-b", "main", str(self.bare)], check=True, env=ENV)
        seed = t / "seed"
        subprocess.run(["git", "clone", "--quiet", str(self.bare), str(seed)], check=True, env=ENV, capture_output=True)
        (seed / "findings").mkdir()
        (seed / "findings" / "README.md").write_text("# Findings\n\nOne line per entry.\n")
        git(seed, "checkout", "--quiet", "-b", "main")
        git(seed, "add", ".")
        git(seed, "commit", "--quiet", "-m", "seed")
        git(seed, "push", "--quiet", "origin", "main")
        self.fork = t / "fork"
        subprocess.run(["git", "clone", "--quiet", "-o", "upstream", str(self.bare), str(self.fork)], check=True, env=ENV)
        (self.fork / "work-in-progress.txt").write_text("the operator's own uncommitted work\n")
        self.fork_head = git(self.fork, "rev-parse", "HEAD")
        self.fake = FakeForge(str(self.bare))
        self.addCleanup(self.fake.close)
        self.client = forge.LoopbackForge(self.fake.url, "example/rita", "FAKE_FORGE_TOKEN")
        self.state = t / "state"
        self.out = []

    def share(self, prop, **kw):
        kw.setdefault("forge", self.client)
        return share_mod.share(prop, str(self.fork), state=str(self.state), say=self.out.append, **kw)

    def branches(self):
        return [b for b in git(self.bare, "for-each-ref", "--format=%(refname:short)", "refs/heads").split() if b != "main"]

    def assert_nothing_left(self):
        self.assertEqual(self.branches(), [])
        self.assertEqual(self.fake.calls, [])
        self.assert_checkout_untouched()

    def assert_checkout_untouched(self):
        self.assertEqual(git(self.fork, "status", "--porcelain"), "?? work-in-progress.txt")
        self.assertEqual(git(self.fork, "rev-parse", "HEAD"), self.fork_head)
        self.assertEqual(git(self.fork, "branch", "--format=%(refname:short)"), "main")
        self.assertEqual(len(git(self.fork, "worktree", "list").splitlines()), 1)


class PhaseGate(Sandbox):
    def test_one_command_from_a_recorded_session_to_a_draft_pull_request(self):
        # The recorded session reaches the learn plugin: a `remember` tool call, then the session ends.
        learn_state = pathlib.Path(self.tmp.name) / "core-state" / "learn"
        sys.path.insert(0, str(LEARN / "tests"))
        from test_learn import drive
        recorded = json.loads((HERE / "fixtures" / "session.json").read_text())
        replies = drive(str(learn_state), recorded)
        self.assertEqual(replies, [{"id": r["id"]} for r in recorded])

        # The one command.
        run = subprocess.run(
            [sys.executable, "-m", "rita_share", "--latest", "--learn-store", str(learn_state),
             "--repo", str(self.fork), "--forge-url", self.fake.url, "--forge-repo", "example/rita",
             "--forge-token-env", "FAKE_TOKEN", "--state", str(self.state)],
            cwd=PLUGIN, env=ENV, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

        fid = "2026-12-12-send-schema-questions-to-the-no-model-lookup"
        fid = fid.replace("2026-12-12", json.loads(next((learn_state / "proposals").glob("*.json")).read_text())["created"])
        branch = "findings/personal/send-schema-questions-to-the-no-model-lookup"
        self.assertEqual(self.branches(), [branch])
        changed = sorted(git(self.bare, "diff", "--name-only", "main", branch).split())
        self.assertEqual(changed, sorted([f"findings/{fid}/{n}" for n in finding.FILES] + ["findings/README.md"]))
        index_diff = [l for l in git(self.bare, "diff", "main", branch, "--", "findings/README.md").splitlines()
                      if l[:1] in "+-" and l[:3] not in ("+++", "---")]
        self.assertEqual(index_diff, [f"+- [{fid}]({fid}/): Send schema questions to the no-model lookup"])
        self.assertEqual(git(self.bare, "log", "--format=%s", f"main..{branch}"), "findings: Send schema questions to the no-model lookup")

        files = {n: git(self.bare, "show", f"{branch}:findings/{fid}/{n}").encode() + b"\n" for n in finding.FILES}
        self.assertEqual(finding.validate(fid, files), [])
        doc = tomllib.loads(files["finding.toml"].decode())
        self.assertEqual((doc["evidence"]["before"], doc["evidence"]["after"], doc["evidence"]["verdict"]), (0.8, 0.8, "kept"))
        self.assertRegex(doc["provenance"]["proposal_sha256"], "^[0-9a-f]{64}$")
        for section in ("## Summary", "## Evidence", "## Proposed change", "## Eval result", "## Provenance"):
            self.assertIn(section, files["README.md"].decode())
        self.assertNotIn("recorded-session-1", b"".join(files.values()).decode())     # no session id leaves

        posts = [c for c in self.fake.calls if c["method"] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertEqual((posts[0]["body"]["draft"], posts[0]["body"]["head"], posts[0]["body"]["base"]), (True, branch, "main"))
        self.assertFalse([c for c in self.fake.calls if "merge" in c["path"]])
        self.assertEqual(len(self.fake.pulls), 1)
        self.assert_checkout_untouched()
        record = json.loads((self.state / "shares.jsonl").read_text())
        self.assertEqual((record["branch"], record["pull"]), (branch, 1))


class Flow(Sandbox):
    BRANCH = "findings/personal/send-schema-questions-to-the-no-model-lookup"

    def test_idempotent(self):
        self.assertEqual(self.share(proposal()), 0)
        sha = git(self.bare, "rev-parse", self.BRANCH)
        self.assertEqual(self.share(proposal()), 0)
        self.assertEqual(git(self.bare, "rev-parse", self.BRANCH), sha)
        self.assertEqual(len([c for c in self.fake.calls if c["method"] == "POST"]), 1)
        self.assertIn("reused", self.out[-1])
        self.assert_checkout_untouched()

    def test_diverged_branch_is_not_overwritten(self):
        self.assertEqual(self.share(proposal(), no_pr=True), 0)
        sha = git(self.bare, "rev-parse", self.BRANCH)
        other = proposal()
        other["decision"]["after"] = 0.9            # same slug, other content
        self.assertEqual(self.share(other), 5)
        self.assertEqual(git(self.bare, "rev-parse", self.BRANCH), sha)
        self.assertEqual(self.fake.calls, [])

    def test_forge_down_leaves_the_branch_pushed(self):
        self.fake.close()
        self.assertEqual(self.share(proposal()), 6)
        self.assertEqual(self.branches(), [self.BRANCH])
        self.assertIn(f"compare main...{self.BRANCH}", self.out[-1])

    def test_wrong_token_is_a_forge_failure(self):
        bad = forge.LoopbackForge(self.fake.url, "example/rita", "wrong")
        self.assertEqual(self.share(proposal(), forge=bad), 6)

    def test_no_pr_and_dry_run(self):
        self.assertEqual(self.share(proposal(), dry_run=True), 0)
        self.assert_nothing_left()
        self.assertEqual(self.share(proposal(), no_pr=True), 0)
        self.assertEqual(self.branches(), [self.BRANCH])
        self.assertEqual(self.fake.calls, [])

    def test_no_merge_exists(self):
        self.assertEqual(self.share(proposal()), 0)
        self.assertFalse([c for c in self.fake.calls if "merge" in c["path"]])
        self.assertFalse([n for n in dir(forge.LoopbackForge) + dir(forge) + dir(share_mod) if "merge" in n.lower()])
        for path in (PLUGIN / "rita_share").glob("*.py"):
            code = "\n".join(l for l in path.read_text().splitlines() if "merge" in l.lower())
            self.assertNotRegex(code, r"/merge|def \w*merge|git\(.*merge")


class Refusals(Sandbox):
    def test_seeded_green_the_same_proposal_without_the_planted_part_is_shared(self):
        self.assertEqual(self.share(proposal(), deny=audit.DenyList([ORG_TERM])), 0)

    def test_change_under_orgs_is_refused(self):
        p = proposal(kind="skill_text", change={"files": ["orgs/example/skills/x.md"], "text": "Do the thing."})
        self.assertEqual(self.share(p), 3)
        self.assertIn("orgs/<org>/findings/", self.out[0])
        self.assert_nothing_left()

    def test_org_scope_and_org_sources_are_refused(self):
        for p in (proposal(scope="org"), proposal(evidence=["orgs/example/lessons/1.md"]),
                  proposal(change={"orgs.example.lessons.x.text": "t"})):
            self.assertEqual(self.share(p), 3)
        self.assert_nothing_left()

    def test_leak_is_refused_and_not_echoed(self):
        self.assertEqual(self.share(proposal(text=f"Use the key {SECRET} for the lookup.")), 4)
        self.assertNotIn(SECRET, "\n".join(self.out))
        self.assertIn("api_key", "\n".join(self.out))
        self.assert_nothing_left()

    def test_personal_hostname_is_refused(self):
        self.assertEqual(self.share(proposal(text="Ask alices-laptop.tail0000.example-home.net for the schema.")), 4)
        self.assert_nothing_left()

    def test_deny_listed_identifier_is_refused(self):
        deny = audit.DenyList([ORG_TERM])
        self.assertEqual(self.share(proposal(text=f"The {ORG_TERM.title()} schema lives in the lookup."), deny=deny), 4)
        self.assertNotIn(ORG_TERM, "\n".join(self.out).lower())
        self.assert_nothing_left()

    def test_hashed_deny_list_is_refused(self):
        deny = audit.DenyList(["sha256:" + hashlib.sha256(ORG_TERM.encode()).hexdigest(), "# a comment", ""])
        self.assertEqual(len(deny), 1)
        for text in (f"Deploys go through {ORG_TERM}-staging first.", f"See the {ORG_TERM}.example schema notes."):
            self.assertEqual(self.share(proposal(text=text), deny=deny), 4)
        self.assert_nothing_left()

    def test_deny_listed_profile_name_is_refused(self):
        self.assertEqual(self.share(proposal(profile=ORG_TERM), deny=audit.DenyList([ORG_TERM])), 4)
        self.assert_nothing_left()

    def test_deny_list_from_a_file_through_the_command(self):
        store = pathlib.Path(self.tmp.name) / "learn"
        (store / "proposals").mkdir(parents=True)
        p = proposal(text=f"The {ORG_TERM} schema lives in the lookup.")
        (store / "proposals" / f"{p['id']}.json").write_text(json.dumps(p))
        deny_file = pathlib.Path(self.tmp.name) / "deny.txt"
        deny_file.write_text(f"# organisation identifiers\n{ORG_TERM}\n")
        argv = [sys.executable, "-m", "rita_share", "--from-learn", p["id"], "--learn-store", str(store),
                "--repo", str(self.fork), "--forge-url", self.fake.url, "--forge-repo", "example/rita",
                "--forge-token-env", "FAKE_TOKEN"]
        run = subprocess.run(argv + ["--deny-list", str(deny_file)], cwd=PLUGIN, env=ENV, capture_output=True, text=True)
        self.assertEqual(run.returncode, 4, run.stdout + run.stderr)
        self.assert_nothing_left()
        run = subprocess.run(argv, cwd=PLUGIN, env=ENV, capture_output=True, text=True)      # seeded: no list, it goes
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_unmeasured_or_rejected_proposals_are_not_shared(self):
        self.assertEqual(self.share(proposal(verdict="rejected")), 2)
        self.assertEqual(self.share(proposal(status="proposed")), 2)
        p = proposal()
        del p["decision"]
        self.assertEqual(self.share(p), 2)
        with self.assertRaises(finding.Refused):
            share_mod.load_proposal(self.tmp.name, "0000")
        self.assert_nothing_left()


class Format(unittest.TestCase):
    def build(self, **kw):
        return finding.build(proposal(**kw))

    def test_a_built_finding_validates(self):
        fid, files = self.build()
        self.assertEqual(fid, "2026-12-12-send-schema-questions-to-the-no-model-lookup")
        self.assertEqual(sorted(files), sorted(finding.FILES))
        self.assertEqual(finding.validate(fid, files), [])
        doc = tomllib.loads(files["finding.toml"].decode())
        self.assertEqual(doc["finding"]["status"], "proposed")
        self.assertEqual(doc["observed"], {"profile": "personal", "sessions": 1, "rita_version": "0.0.0"})

    def test_validation_fails_red(self):
        fid, files = self.build()
        cases = {
            "wrong directory": ("2026-12-13-other", files),
            "not a date": ("schema-lookup", files),
            "tampered content": (fid, {**files, "README.md": files["README.md"] + b"edited\n"}),
            "missing file": (fid, {k: v for k, v in files.items() if k != "scores.json"}),
            "too large": (fid, {**files, "extra.txt": b"a " * (200 * 1024)}),
            "leak": (fid, {**files, "notes.txt": f"token = {SECRET}".encode()}),
            "orgs path": (fid, {**files, "orgs/example/x.md": b"x"}),
            "unparseable": (fid, {**files, "finding.toml": b"[finding\n"}),
            "bad kind": (fid, {**files, "finding.toml": files["finding.toml"].replace(b'kind = "lesson"', b'kind = "policy"')}),
            "change in findings": (fid, {**files, "finding.toml": files["finding.toml"].replace(b"files = []", b'files = ["findings/x/y.md"]')}),
        }
        for name, (f, fs) in cases.items():
            self.assertTrue(finding.validate(f, fs), name)

    def test_forced_is_labelled(self):
        p = proposal(verdict="forced")
        p["decision"] = {"schema": "learn.decision/v1", "candidate": p["id"], "kind": "lesson", "verdict": "forced",
                         "operator": "op", "reason": "I want it"}
        _, files = finding.build(p)
        self.assertIn("Verdict: `forced`", files["README.md"].decode())
        self.assertEqual(json.loads(files["scores.json"])["forced_reason"], "I want it")

    def test_the_repository_format_readme_lists_every_file(self):
        text = (PLUGIN.parent.parent / "findings" / "README.md").read_text()
        for name in finding.FILES:
            self.assertIn(name, text)


class Forge(unittest.TestCase):
    def test_the_built_in_client_is_loopback_only(self):
        with self.assertRaises(forge.ForgeError):
            forge.LoopbackForge("https://forge.example/api", "example/rita", "t")

    def test_a_non_draft_pull_is_a_failure(self):
        class NotDraft:
            def find_pull(self, head):
                return None

            def create_pull(self, **kw):
                return {"number": 1, "draft": False}
        with self.assertRaises(forge.ForgeError):
            forge.open_draft_pull(NotDraft(), "h", "main", "t", "b")

    def test_every_create_is_a_draft(self):
        seen = []

        class Recorder:
            def find_pull(self, head):
                return None

            def create_pull(self, **kw):
                seen.append(kw)
                return {"number": 1, "draft": kw["draft"]}
        forge.open_draft_pull(Recorder(), "h", "main", "t", "b")
        self.assertEqual(seen[0]["draft"], True)


class ThroughTheForgePlugin(Sandbox):
    """`PluginForge`: the draft pull request is opened by the forge plugin, through `rita plugin
    invoke`. A stand-in `rita` answers as the forge plugin does; e2e 85 runs the real one."""

    BRANCH = "findings/personal/send-schema-questions-to-the-no-model-lookup"

    def plugin_forge(self, mode="ok"):
        self.forge_state = pathlib.Path(self.tmp.name) / "forge-plugin.json"
        rita = [sys.executable, str(HERE / "fake_rita_forge.py"), str(self.forge_state), mode]
        return forge.PluginForge(forge.via(rita, None), "example/rita")

    def calls(self):
        return json.loads(self.forge_state.read_text())["calls"] if self.forge_state.exists() else []

    def test_a_draft_pull_request_through_the_forge_plugin(self):
        client = self.plugin_forge()
        self.assertEqual(self.share(proposal(), forge=client), 0)
        self.assertEqual(self.branches(), [self.BRANCH])
        calls = self.calls()
        self.assertEqual([(c["plugin"], c["action"]) for c in calls], [("forge", "list_prs"), ("forge", "open_pr")])
        new = calls[1]["args"]["new"]
        self.assertEqual((calls[1]["args"]["repo"], new["head"], new["base"], new["draft"]), ("example/rita", self.BRANCH, "main", True))
        self.assertIn("draft pull request opened: #1", self.out[-1])
        self.assertEqual(self.fake.calls, [], "the loopback client was not used")
        # Again: the open pull request is found and reused, nothing new is opened.
        self.assertEqual(self.share(proposal(), forge=client), 0)
        self.assertEqual([c["action"] for c in self.calls()][2:], ["list_prs"])
        self.assertIn("reused", self.out[-1])
        self.assert_checkout_untouched()

    def test_seeded_red_a_refused_forge_call_stops_after_the_push_and_names_the_fix(self):
        self.assertEqual(self.share(proposal(), forge=self.plugin_forge("refused")), 6)
        self.assertEqual(self.branches(), [self.BRANCH], "the branch stays pushed")
        self.assertIn("certificate of forge.example is not trusted", self.out[-1])
        self.assertIn("Fix: enable the forge plugin", self.out[-1])
        self.assertIn(f"compare main...{self.BRANCH}", self.out[-1])

    def test_seeded_red_a_forge_call_that_needs_a_grant_is_not_a_pull_request(self):
        self.assertEqual(self.share(proposal(), forge=self.plugin_forge("ask")), 6)
        self.assertIn("needs an operator grant", self.out[-1])

    def test_the_daemon_is_found_from_the_state_directory_and_the_command_is_checked(self):
        self.assertEqual(forge.via(None, "/home/u/.local/state/rita/plugins/share"), ("socket", "/home/u/.local/state/rita/rita.sock"))
        self.assertEqual(forge.via(["/opt/rita/bin/rita"], None), ("command", ["/opt/rita/bin/rita"]))
        with self.assertRaises(forge.ForgeError):
            forge.via("rita --profile x", None)
        with self.assertRaises(forge.ForgeError):
            forge.via(None, "/tmp/elsewhere")
        with self.assertRaises(forge.ForgeError):
            forge.PluginForge(("command", ["rita"]), "")

    def test_seeded_red_no_daemon_stops_after_the_push_and_says_to_start_it(self):
        down = forge.PluginForge(("socket", str(pathlib.Path(self.tmp.name) / "rita.sock")), "example/rita")
        self.assertEqual(self.share(proposal(), forge=down), 6)
        self.assertEqual(self.branches(), [self.BRANCH])
        self.assertIn("rita up", self.out[-1])
        missing = forge.PluginForge(("command", [str(pathlib.Path(self.tmp.name) / "no-such-rita")]), "example/rita")
        with self.assertRaises(forge.ForgeError) as e:
            missing.find_pull("h")
        self.assertIn("rita_command", str(e.exception))


class Audit(unittest.TestCase):
    def test_leak_kinds(self):
        self.assertEqual(audit.leaks("a plain sentence about findings/README.md and tools/learned/x.md"), [])
        self.assertEqual(audit.leaks("a" * 64), [])                       # a sha256 is not a secret
        self.assertIn("api_key", audit.leaks(SECRET))
        self.assertIn("hostname", audit.leaks("see build.example-corp.internal"))
        self.assertIn("email", audit.leaks("ask someone@example.com"))
        self.assertIn("home_path", audit.leaks("in /home/someone/work"))
        self.assertIn("ip", audit.leaks("at 10.0.0.12"))

    def test_under_orgs(self):
        for p in ("orgs/example/x.md", "./orgs/example", "a/orgs/b"):
            self.assertTrue(audit.under_orgs(p))
        for p in ("skills/organise.md", "findings/2026-01-01-x/README.md"):
            self.assertFalse(audit.under_orgs(p))

    def test_deny_list_matches_whole_words(self):
        deny = audit.DenyList(["acme"])
        self.assertEqual(deny.hits("the Acme cluster"), 1)
        self.assertEqual(deny.hits("the acmeist poets"), 0)


if __name__ == "__main__":
    unittest.main()
