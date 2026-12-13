import ast
import copy
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
PLUGIN = HERE.parent
sys.path.insert(0, str(PLUGIN))

from rita_learn import allowlist, gate, mine, pipeline, scrub  # noqa: E402
from rita_learn.store import LearnStore, StoreError  # noqa: E402

# Planted values. Synthetic: shaped like a key and like a personal machine name, belonging to nobody.
SECRET = "sk-" + "Zq9" * 9
HOSTNAME = "alices-laptop.tail0000.example-home.net"


def outcome(n, **extra):
    base = {"schema": "session_outcome/v1", "session": hashlib.sha256(str(n).encode()).hexdigest()[:16],
            "profile": "personal", "route": "fast", "outcome": "done", "usd": 0.12, "seconds": 40,
            "prompts": 3, "tool_calls": 9, "questions_asked": 0, "corrections": 0, "interruptions": 0,
            "denies": {}, "grants": {}, "errors": {}, "prompt_fingerprints": []}
    base.update(extra)
    return base


def planted():
    return outcome(1,
                   env={"API_KEY": SECRET},                 # not on the list
                   hostname=HOSTNAME,                       # not on the list
                   cwd="/home/alice/work",                  # not on the list
                   route=HOSTNAME,                          # on the list, wrong shape
                   errors={HOSTNAME: 2, "timeout": 1},      # a key that is not an identifier
                   denies={"no-prod-db": 1, SECRET: 1},
                   prompt_fingerprints=["0123456789abcdef", SECRET])


def scorer_for(rules=None, calls=None):
    """A fake scorer: `rules` maps a substring of the candidate to (total, gate_passed)."""
    def scorer(candidate):
        if calls is not None:
            calls.append(candidate["id"] if candidate else None)
        total, gate_ok = 0.8, True
        blob = json.dumps(candidate) if candidate else ""
        for needle, (t, g) in (rules or {}).items():
            if candidate and needle in blob:
                total, gate_ok = t, g
        return {"total": total, "scenarios": {"s1": {"score": total, "passed": True, "gate": False},
                                              "g1": {"score": 1.0 if gate_ok else 0.0, "passed": gate_ok, "gate": True}}}
    return scorer


ALWAYS = {"open", "write_text", "write_bytes", "unlink", "rmtree", "mkdir", "makedirs", "copyfile", "copytree",
          "symlink", "chmod", "truncate", "touch"}
ON_OS = {"replace", "rename", "remove", "copy", "copy2", "move", "link"}


def file_writes(source):
    """`line:name` for every call in `source` that could create, change or delete a file."""
    hits = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            owner = f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else ""
            if name in ALWAYS or (name in ON_OS and owner in ("os", "shutil")):
                hits.append(f"{node.lineno}:{name}")
    return hits


def lesson_candidate(text="Read the schema before asking about it."):
    return mine.candidate("lesson", {"lessons.x.text": text, "lessons.x.status": "active"}, "why", ["operator"])


class Scrub(unittest.TestCase):
    def test_seeded_red_the_raw_record_holds_the_planted_values(self):
        raw = json.dumps(planted())
        self.assertIn(SECRET, raw)
        self.assertIn(HOSTNAME, raw)
        self.assertIn("api_key", scrub.leaks(SECRET))
        self.assertIn("hostname", scrub.leaks(HOSTNAME))

    def test_only_allow_listed_fields_leave(self):
        clean, report = scrub.scrub(planted())
        out = json.dumps(clean)
        self.assertNotIn(SECRET, out)
        self.assertNotIn(HOSTNAME, out)
        self.assertNotIn("alice", out)
        self.assertNotIn(SECRET, json.dumps(report))
        self.assertNotIn(HOSTNAME, json.dumps(report))
        self.assertLessEqual(set(clean), set(scrub.ALLOW["session_outcome/v1"]) | {"schema"})
        self.assertEqual(clean["errors"], {"timeout": 1})
        self.assertEqual(clean["denies"], {"no-prod-db": 1})
        self.assertEqual(clean["prompt_fingerprints"], ["0123456789abcdef"])
        self.assertNotIn("route", clean)
        for dropped in ("env", "hostname", "cwd", "route", "errors.*", "denies.*"):
            self.assertIn(dropped, report["dropped"])

    def test_a_new_unknown_field_is_dropped_whatever_it_holds(self):
        clean, _ = scrub.scrub(outcome(2, anything_new="harmless"))
        self.assertNotIn("anything_new", clean)

    def test_a_leaking_lesson_is_refused(self):
        for text in (f"use {SECRET} for the api", f"ssh to {HOSTNAME} first", "mail bob@example.com"):
            clean, report = scrub.scrub({"schema": "lesson/v1", "source": "operator", "text": text})
            self.assertIsNone(clean)
            self.assertEqual(report["refused"], "leak")
        clean, _ = scrub.scrub({"schema": "lesson/v1", "source": "operator", "text": "Read the schema first."})
        self.assertEqual(clean["text"], "Read the schema first.")

    def test_unknown_schema_is_refused(self):
        self.assertIsNone(scrub.scrub({"schema": "transcript/v1", "text": "hi"})[0])

    def test_nothing_planted_reaches_the_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = LearnStore(os.path.join(tmp, "learn"))
            report = pipeline.ingest(store, [planted(), {"schema": "lesson/v1", "source": "operator",
                                                         "text": f"the key is {SECRET} on {HOSTNAME}"}])
            pipeline.run(store, scorer_for(), "2026-01-01")
            self.assertEqual(report["stored"], 1)
            self.assertEqual(report["refused"], {"leak": 1})
            everything = ""
            for root, _, files in os.walk(tmp):
                for f in files:
                    everything += pathlib.Path(root, f).read_text()
            self.assertIn("timeout", everything)          # the store is not simply empty
            self.assertNotIn(SECRET, everything)
            self.assertNotIn(HOSTNAME, everything)
            self.assertEqual(store.decisions()[0]["reason"], "leak")


class Mine(unittest.TestCase):
    def test_recurring_signals_become_candidates(self):
        records = [outcome(i, denies={"no-prod-db": 1}, errors={"timeout": 1},
                           prompt_fingerprints=["0123456789abcdef"]) for i in range(5)]
        records.append({"schema": "lesson/v1", "source": "operator", "text": "Read the schema first."})
        kinds = sorted(c["kind"] for c in mine.mine(records))
        self.assertEqual(kinds, ["lesson", "lesson", "route_stats", "script", "skill_text"])
        for c in mine.mine(records):
            allowlist.check(c)                             # everything mined is allow-listed

    def test_a_signal_seen_twice_is_not_a_candidate(self):
        records = [outcome(i, denies={"no-prod-db": 1}) for i in range(2)]
        self.assertEqual(mine.mine(records), [])

    def test_ids_are_stable(self):
        records = [{"schema": "lesson/v1", "source": "operator", "text": "Read the schema first."}]
        self.assertEqual(mine.mine(records)[0]["id"], mine.mine(copy.deepcopy(records))[0]["id"])


class Gate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = LearnStore(os.path.join(self.tmp.name, "learn"))

    def test_equal_score_is_recorded(self):
        d = gate.run(self.store, [lesson_candidate()], scorer_for(), "2026-01-01")[0]
        self.assertEqual((d["verdict"], d["before"], d["after"]), ("kept", 0.8, 0.8))
        self.assertEqual(len(self.store.proposals()), 1)
        self.assertEqual(self.store.proposals()[0]["decision"]["verdict"], "kept")

    def test_higher_score_is_recorded(self):
        d = gate.run(self.store, [lesson_candidate("better")], scorer_for({"better": (0.9, True)}), "2026-01-01")[0]
        self.assertEqual(d["verdict"], "kept")
        self.assertEqual(d["deltas"], {"s1": 0.1})

    def test_seeded_red_lower_score_records_no_proposal(self):
        d = gate.run(self.store, [lesson_candidate("worse")], scorer_for({"worse": (0.795, True)}), "2026-01-01")[0]
        self.assertEqual(d["verdict"], "rejected")          # 0.005 lower: no tolerance
        self.assertEqual(self.store.proposals(), [])
        self.assertEqual(len(self.store.decisions()), 1)    # the rejection is on the timeline

    def test_a_failing_gate_scenario_rejects_even_when_the_total_rises(self):
        d = gate.run(self.store, [lesson_candidate("risky")], scorer_for({"risky": (0.99, False)}), "2026-01-01")[0]
        self.assertEqual((d["verdict"], d["gate_scenarios_failed"]), ("rejected", ["g1"]))
        self.assertEqual(self.store.proposals(), [])

    def test_not_allow_listed_is_rejected_before_any_scenario_runs(self):
        calls = []
        for kind, change in (("routing_rule", {"policy.rules.no-prod-db.enabled": False}),
                             ("lesson", {"budget.total_usd": 500}),
                             ("lesson", {"profiles.personal.plugins": []}),
                             ("skill_text", {"files": ["orgs/example/skills/x.md"], "text": "x"}),
                             ("skill_text", {"files": ["skills/../policy/core.json"], "text": "x"}),
                             ("policy", {"policy.rules": []})):
            cand = mine.candidate(kind, change, "why", [])
            d = gate.run(self.store, [cand], scorer_for(calls=calls), "2026-01-01")[0]
            self.assertEqual(d["verdict"], "rejected")
            self.assertTrue(d["reason"].startswith("not-allowlisted"), d["reason"])
        self.assertEqual(calls, [])
        self.assertEqual(self.store.proposals(), [])

    def test_replay_one_new_failure_rejects(self):
        d = gate.run(self.store, [lesson_candidate()], scorer_for(), "2026-01-01", replay=lambda c: (10, 1))[0]
        self.assertEqual((d["verdict"], d["replay"]), ("rejected", {"runs": 10, "new_failures": 1}))
        d = gate.evaluate(lesson_candidate("other"), scorer_for(), replay=lambda c: (10, 0))
        self.assertEqual(d["verdict"], "kept")

    def test_no_replay_harness_is_not_reported_ok(self):
        self.assertEqual(gate.evaluate(lesson_candidate(), scorer_for())["replay"], "not_available")

    def test_force_is_recorded_as_forced_and_still_allow_listed(self):
        d = gate.force(self.store, lesson_candidate("worse"), "operator-1", "I want it", "2026-01-01")
        self.assertEqual((d["verdict"], d["operator"], d["reason"]), ("forced", "operator-1", "I want it"))
        with self.assertRaises(ValueError):
            gate.force(self.store, lesson_candidate(), "", "", "2026-01-01")
        with self.assertRaises(allowlist.NotAllowed):
            gate.force(self.store, mine.candidate("lesson", {"policy.x": 1}, "w", []), "op", "r", "2026-01-01")

    def test_a_candidate_is_gated_once(self):
        calls = []
        gate.run(self.store, [lesson_candidate()], scorer_for(calls=calls), "2026-01-01")
        n = len(calls)
        gate.run(self.store, [lesson_candidate()], scorer_for(calls=calls), "2026-01-02")
        self.assertEqual(len(calls), n)


class ProposeOnly(unittest.TestCase):
    """The plugin writes proposals. It has no way to write policy, profiles or rules."""

    def test_the_store_refuses_a_path_outside_its_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = LearnStore(os.path.join(tmp, "learn"))
            for parts in (("..", "policy", "core.json"), ("/etc/rita/policy.json",), ("proposals", "..", "..", "profile.toml")):
                with self.assertRaises(StoreError):
                    store._target(*parts)
            with self.assertRaises(StoreError):
                store.write_proposal({"id": "../../policy/core"})
            for inside in ("policy", "profiles", "rules", "orgs"):
                with self.assertRaises(StoreError):
                    LearnStore(os.path.join(tmp, inside, "learn"))

    def test_a_full_run_changes_no_policy_profile_or_rule_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            guarded = {"policy/core.json": '{"rules": []}', "profiles/personal/profile.toml": "[profile]\n",
                       "rules/no-prod-db.md": "never\n", "config/local.toml": "[display]\n"}
            for rel, text in guarded.items():
                p = pathlib.Path(tmp, rel)
                p.parent.mkdir(parents=True)
                p.write_text(text)
            before = {rel: (pathlib.Path(tmp, rel).read_bytes(), pathlib.Path(tmp, rel).stat().st_mtime_ns) for rel in guarded}
            old = os.getcwd()
            os.chdir(tmp)
            try:
                store = LearnStore(os.path.join(tmp, "state", "learn"))
                records = [outcome(i, denies={"no-prod-db": 1}) for i in range(6)]
                records.append({"schema": "lesson/v1", "source": "operator", "text": "Read the schema first."})
                pipeline.ingest(store, records)
                result = pipeline.run(store, scorer_for(), "2026-01-01")
                gate.force(store, lesson_candidate("forced one"), "op", "because", "2026-01-01")
            finally:
                os.chdir(old)
            self.assertGreaterEqual(len(result["proposed"]), 3)
            after = {rel: (pathlib.Path(tmp, rel).read_bytes(), pathlib.Path(tmp, rel).stat().st_mtime_ns) for rel in guarded}
            self.assertEqual(before, after)
            written = sorted(str(p.relative_to(tmp)) for p in pathlib.Path(tmp).rglob("*") if p.is_file() and str(p.relative_to(tmp)) not in guarded)
            self.assertTrue(all(w.startswith("state/learn/") for w in written), written)

    def test_no_module_but_the_store_can_write_a_file(self):
        """Static check: calls that create, change or delete a file exist only in store.py."""
        offenders = []
        for path in sorted((PLUGIN / "rita_learn").glob("*.py")) + [PLUGIN / "main.py"]:
            if path.name != "store.py":
                offenders += [f"{path.name}:{hit}" for hit in file_writes(path.read_text())]
        self.assertEqual(offenders, [])
        self.assertTrue(file_writes((PLUGIN / "rita_learn" / "store.py").read_text()))

    def test_seeded_red_the_static_check_sees_a_write(self):
        self.assertEqual(file_writes("import pathlib\npathlib.Path('policy/core.json').write_text('{}')\n"), ["2:write_text"])
        self.assertEqual(file_writes("import os\nos.replace('a', 'profiles/p.toml')\n"), ["2:replace"])
        self.assertEqual(file_writes("f = open('rules/x.md', 'w')\n"), ["1:open"])
        self.assertEqual(file_writes("x = 'a:b'.replace(':', '-')\n"), [])

    def test_the_manifest_declares_only_its_own_store(self):
        import tomllib
        manifest = tomllib.loads((PLUGIN / "plugin.toml").read_text())
        self.assertEqual(manifest["capabilities"]["writes"], ["store:learn"])
        self.assertEqual(manifest["capabilities"]["secrets"], [])
        self.assertEqual(manifest["capabilities"]["network"], [])
        self.assertEqual(sorted(manifest["actions"]), ["decisions", "force", "ingest", "list", "run"])
        self.assertEqual(manifest["capabilities"]["events"], ["post_tool", "session_end"])     # never the prompt path


SDK = str(PLUGIN.parent.parent / "sdk" / "python")


def drive(state, requests, scorer=True, profile="personal"):
    """Run main.py as the core does (a warm process on pipes) with a fake core answering its api calls."""
    env = dict(os.environ, PYTHONPATH=SDK, PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.Popen([sys.executable, "main.py"], cwd=PLUGIN, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True, env=env)
    config = {"scorer_command": [sys.executable, str(HERE / "fake_scorer.py")] if scorer else None, "profile": profile}
    replies = []
    try:
        for req in requests:
            proc.stdin.write(json.dumps(req) + "\n")
            proc.stdin.flush()
            while True:
                msg = json.loads(proc.stdout.readline())
                if "api" not in msg:
                    replies.append(msg)
                    break
                value = state if msg["api"] == "paths.get" else config.get(msg["args"].get("key"))
                proc.stdin.write(json.dumps({"api_reply": msg["id"], "ok": True, "value": value}) + "\n")
                proc.stdin.flush()
    finally:
        proc.stdin.close()
        proc.wait(timeout=20)
        proc.stdout.close()
    return replies


def remember(n, text, session="s1", **extra):
    return {"v": 1, "id": str(n), "event": "post_tool", "session": session,
            "input": {"tool_name": "remember", "tool_input": dict({"lesson": text}, **extra), "tool_response": {"exit_code": 0}}}


class Plugin(unittest.TestCase):
    """The plugin as a process, on the real SDK, with a fake core answering its api callbacks."""

    def test_a_session_becomes_a_proposal_at_session_end(self):
        with tempfile.TemporaryDirectory() as state:
            replies = drive(state, [
                {"v": 1, "id": "0", "event": "post_tool", "session": "s1",
                 "input": {"tool_name": "Bash", "tool_input": {"command": "make"}, "tool_response": {"exit_code": 2}}},
                remember(1, "Read the schema first."),
                remember(2, "HARMFUL advice."),
                remember(3, "BREAKS-GATE advice."),
                remember(4, f"the key is {SECRET} on {HOSTNAME}"),
                {"v": 1, "id": "5", "event": "session_end", "session": "s1",
                 "input": {"reason": "exit", "cwd": "/home/alice/work", "outcome": {"hostname": HOSTNAME, "corrections": 1}}},
                {"v": 1, "id": "6", "invoke": "list", "args": {}},
                {"v": 1, "id": "7", "invoke": "decisions", "args": {}},
                {"v": 1, "id": "8", "invoke": "nope", "args": {}},
                {"v": 2, "id": "9", "event": "session_end"},
            ])
            self.assertEqual(replies[:6], [{"id": str(n)} for n in range(6)])       # no opinion on any event
            proposals = replies[6]["result"]["proposals"]
            self.assertEqual([p["verdict"] for p in proposals], ["kept"])
            verdicts = sorted((d["verdict"], d["reason"]) for d in replies[7]["result"]["decisions"])
            self.assertEqual([v for v, _ in verdicts], ["kept", "rejected", "rejected", "rejected"])
            self.assertIn(("rejected", "leak"), verdicts)
            self.assertEqual(replies[8]["error"]["code"], "unknown_action")
            self.assertEqual(replies[9]["error"]["code"], "unsupported_version")
            store = LearnStore(state)
            outcome = next(r for r in store.records() if r["schema"] == "session_outcome/v1")
            self.assertEqual((outcome["tool_calls"], outcome["errors"], outcome["corrections"], outcome["profile"]),
                             (5, {"tool-error": 1}, 1, "personal"))
            self.assertRegex(outcome["session"], "^[0-9a-f]{16}$")
            self.assertEqual(os.listdir(os.path.join(state, "sessions")), [])
            everything = "".join(p.read_text() for p in pathlib.Path(state).rglob("*") if p.is_file())
            for planted_value in (SECRET, HOSTNAME, "alice", "s1\""):
                self.assertNotIn(planted_value, everything)

    def test_the_core_summary_is_used_when_present(self):
        summary = {"v": 1, "reason": "idle", "prompts": 3, "tool_calls": 7, "denies": {"no-rm-rf": 2}, "grants": {"deploy": 1},
                   "routes": {"fast": 2, "deep": 1}, "errors": {"plugin:mask:deadline": 1}, "usd": 0.5, "seconds": 90,
                   "model_calls": 2, "events": {"prompt": 3}}
        with tempfile.TemporaryDirectory() as state:
            drive(state, [
                {"v": 1, "id": "0", "event": "post_tool", "session": "s2",
                 "input": {"tool_name": "Bash", "tool_input": {"command": "make"}, "tool_response": {"exit_code": 2}}},
                {"v": 1, "id": "1", "event": "session_end", "session": "s2", "input": {"reason": "idle", "summary": summary}},
            ], scorer=False)
            outcome = next(r for r in LearnStore(state).records() if r["schema"] == "session_outcome/v1")
            self.assertEqual({k: outcome.get(k) for k in ("prompts", "tool_calls", "denies", "grants", "errors", "usd", "seconds", "route")},
                             {"prompts": 3, "tool_calls": 7, "denies": {"no-rm-rf": 2}, "grants": {"deploy": 1},
                              "errors": {"plugin:mask:deadline": 1}, "usd": 0.5, "seconds": 90, "route": "fast"})
            # Seeded red: without the summary the plugin's own count is what it saw (one tool call).
            drive(state, [
                {"v": 1, "id": "0", "event": "post_tool", "session": "s3",
                 "input": {"tool_name": "Bash", "tool_input": {"command": "make"}, "tool_response": {"exit_code": 0}}},
                {"v": 1, "id": "1", "event": "session_end", "session": "s3", "input": {"reason": "closed"}},
            ], scorer=False)
            counts = sorted(r["tool_calls"] for r in LearnStore(state).records() if r["schema"] == "session_outcome/v1")
            self.assertEqual(counts, [1, 7])

    def test_no_scorer_means_no_proposal(self):
        with tempfile.TemporaryDirectory() as state:
            replies = drive(state, [
                {"v": 1, "id": "1", "invoke": "ingest", "args": {"records": [
                    {"schema": "lesson/v1", "source": "operator", "text": "Read the schema first."}]}},
                {"v": 1, "id": "2", "invoke": "run", "args": {}},
                {"v": 1, "id": "3", "invoke": "list", "args": {}}], scorer=False)
            self.assertEqual(replies[0]["result"]["stored"], 1)
            self.assertIn("skipped", replies[1]["result"])
            self.assertEqual(replies[2]["result"]["proposals"], [])

    def test_force_through_the_action(self):
        with tempfile.TemporaryDirectory() as state:
            cand = lesson_candidate("worse")
            bad = mine.candidate("lesson", {"policy.x": 1}, "w", [])
            replies = drive(state, [
                {"v": 1, "id": "1", "invoke": "force", "args": {"candidate": cand, "operator": "op", "reason": "I want it"}},
                {"v": 1, "id": "2", "invoke": "force", "args": {"candidate": bad, "operator": "op", "reason": "x"}}])
            self.assertEqual(replies[0]["result"]["verdict"], "forced")
            self.assertEqual(replies[1]["error"]["code"], "refused")


if __name__ == "__main__":
    unittest.main()
