"""Tests for agent definitions: validation (every rule seen failing), inheritance, generation,
scaffolding, the neutral input formats, and the shipped agents against the fake model."""

import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT.parents[1] / "sdk" / "python"
for _p in (str(ROOT), str(SDK)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import importlib.util  # noqa: E402
import os  # noqa: E402

import rita_sdk as rita  # noqa: E402

from agentdef import cli, generate, hotjar_stub, scaffold, schema, signals, simulate, wire  # noqa: E402

_spec = importlib.util.spec_from_file_location("agents_plugin_main", ROOT / "main.py")
_spec.loader.exec_module(importlib.util.module_from_spec(_spec))
SHIPPED = ROOT.parents[1] / "agents"

VALID = '''[agent]
id = "watcher"
purpose = "Watch one thing and report what it sees"
model = "alias:general"

[triggers]
events = ["alert.fired"]

[skills]
use = ["signals:read", "infra:status"]

[policy]
scope = "read-only"
grants = ["infra:restart"]
pregrant = ["infra:restart@dev"]
deny = ["infra:destroy"]

[budget]
usd_per_run = 1

[report]
channel = "log:stdout"
'''


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name) / "agents"
        self.dir.mkdir()

    def put(self, agent_id, text):
        (self.dir / f"{agent_id}.toml").write_text(text)

    def problems(self, agent_id="watcher"):
        with self.assertRaises(schema.DefinitionError) as ctx:
            schema.load(agent_id, self.dir)
        return ctx.exception.problems

    def copy_shipped(self):
        shutil.rmtree(self.dir)
        shutil.copytree(SHIPPED, self.dir)


class ValidationTests(Case):
    def test_the_base_definition_is_valid(self):
        self.put("watcher", VALID)
        agent = schema.load("watcher", self.dir)
        self.assertEqual((agent.scope, agent.profile, agent.isolation, agent.masking), ("read-only", "default", "shared", "off"))

    # Each row: (what to change in VALID, a fragment of the problem that must be reported).
    SEEDED = [
        (('id = "watcher"', 'id = "other"'), "the file is watcher.toml"),
        (('id = "watcher"', 'id = "Bad_Id"'), "agent.id must be"),
        (('purpose = "Watch one thing and report what it sees"', 'purpose = "x"'), "agent.purpose"),
        (('purpose = "Watch one thing and report what it sees"\n', ""), "agent.purpose is required"),
        (('model = "alias:general"', 'model = "some-vendor-model-4"'), "must be an alias"),
        (('model = "alias:general"\n', ""), "agent.model is required"),
        (('[triggers]\nevents = ["alert.fired"]\n', ""), "at least one of loop, events or schedule"),
        (('events = ["alert.fired"]', 'events = ["Alert Fired"]'), "triggers.events"),
        (('events = ["alert.fired"]', 'schedule = "every day"'), "five-field cron"),
        (('events = ["alert.fired"]', 'loop = "loops/absent.json"'), "does not exist"),
        (('events = ["alert.fired"]', 'loop = "../outside.json"'), "inside the agents directory"),
        (('use = ["signals:read", "infra:status"]', "use = []"), "skills.use is required"),
        (('use = ["signals:read", "infra:status"]', 'use = "signals:read"'), "must be a list of strings"),
        (('use = ["signals:read", "infra:status"]', 'use = ["signals:read", "signals:read"]'), "duplicates"),
        (('use = ["signals:read", "infra:status"]', 'use = ["signals:read", "infra:restart"]'), "it never holds it"),
        (('use = ["signals:read", "infra:status"]', 'use = ["signals:read", "infra:apply"]'), "changes things"),
        (('use = ["signals:read", "infra:status"]', 'use = ["signals:read", "infra:destroy"]'), "both used and denied"),
        (('scope = "read-only"', 'scope = "admin"'), "policy.scope must be one of"),
        (('grants = ["infra:restart"]', 'grants = ["infra:status", "infra:restart"]'), "not a write verb"),
        (('grants = ["infra:restart"]', 'grants = ["restart"]'), "not well formed"),
        (('pregrant = ["infra:restart@dev"]', 'pregrant = ["infra:restart@production"]'), "production always asks"),
        (('pregrant = ["infra:restart@dev"]', 'pregrant = ["infra:restart@prod"]'), "production always asks"),
        (('pregrant = ["infra:restart@dev"]', 'pregrant = ["infra:rollback@dev"]'), "not in policy.grants"),
        (('pregrant = ["infra:restart@dev"]', 'pregrant = ["infra:restart@*"]'), "not well formed"),
        (('deny = ["infra:destroy"]', 'deny = ["infra:destroy"]\nisolation = "sealed"'), "policy.isolation"),
        (('deny = ["infra:destroy"]', 'deny = ["infra:destroy"]\nmasking = "maybe"'), "policy.masking"),
        (("usd_per_run = 1", "usd_per_run = 0"), "positive number"),
        (("usd_per_run = 1", 'usd_per_run = "lots"'), "positive number"),
        (("usd_per_run = 1", "max_turns = 5"), "an agent with no budget does not start"),
        (("usd_per_run = 1", "usd_per_run = 1\nmax_turns = 1.5"), "max_turns"),
        (('channel = "log:stdout"', 'channel = "stdout"'), "report.channel must be"),
        (('[report]\nchannel = "log:stdout"\n', ""), "somewhere to escalate"),
        (('scope = "read-only"', 'scope = "read-only"\nscop = "write"'), "unknown key policy.scop"),
        (("[budget]", "[bugdet]"), "unknown table [bugdet]"),
        (('[agent]\nid = "watcher"', '[agnet]\nid = "watcher"'), "missing [agent]"),
        (('id = "watcher"', 'id = "watcher'), "not valid TOML"),
        (('id = "watcher"', 'id = "watcher"\nextends = "ghost"'), "no definition at ghost.toml"),
    ]

    def test_every_rule_is_seen_failing(self):
        for (old, new), fragment in self.SEEDED:
            self.assertIn(old, VALID, old)
            self.put("watcher", VALID.replace(old, new))
            problems = self.problems()
            self.assertTrue(any(fragment in p for p in problems), f"{new!r}: wanted {fragment!r} in {problems}")

    def test_all_problems_are_reported_at_once(self):
        self.put("watcher", VALID.replace("usd_per_run = 1", "usd_per_run = 0").replace('channel = "log:stdout"', 'channel = "x"'))
        self.assertEqual(len(self.problems()), 2)

    def test_skill_rules_bind_review_and_feedback(self):
        self.put("watcher", VALID.replace('use = ["signals:read", "infra:status"]', 'use = ["review:run"]'))
        problems = self.problems()
        self.assertTrue(any("fresh-context" in p for p in problems))
        self.assertTrue(any("'forge:merge'" in p for p in problems))
        self.assertTrue(any("'forge:approve'" in p for p in problems))
        self.put("watcher", VALID.replace('use = ["signals:read", "infra:status"]', 'use = ["feedback:read"]'))
        self.assertTrue(any("masking must be 'required'" in p for p in self.problems()))

    def test_loop_spec_rules(self):
        (self.dir / "loops").mkdir()
        good = {"schema": "loop-spec/v1", "id": "watch", "kind": "sentinel", "cadence": {"cron": "*/5 * * * *"},
                "stop": {"operator_stop": True, "complete_when": "unextracted"}}
        self.put("watcher", VALID.replace('events = ["alert.fired"]', 'loop = "loops/w.json"'))
        (self.dir / "loops/w.json").write_text(json.dumps(good))
        schema.load("watcher", self.dir)
        for change, fragment in [({"stop": {"operator_stop": False}}, "operator_stop must be true"),
                                 ({"stop": {"operator_stop": True}}, "complete_when is required"),
                                 ({"kind": "forever"}, "kind must be"), ({"cadence": {"cron": "hourly"}}, "cadence.cron"),
                                 ({"schema": "loop-spec/v0"}, "schema must be"), ({"id": ""}, "id is missing")]:
            (self.dir / "loops/w.json").write_text(json.dumps({**good, **change}))
            self.assertTrue(any(fragment in p for p in self.problems()), fragment)
        (self.dir / "loops/w.json").write_text("{not json")
        self.assertTrue(any("is not JSON" in p for p in self.problems()))

    def test_bad_ids_and_missing_files(self):
        for bad in ["", "../x", "A", "a b", None]:
            with self.assertRaises(schema.DefinitionError):
                schema.load(bad, self.dir)
        self.assertEqual(self.problems("nobody"), ["no definition at nobody.toml"])


class InheritanceTests(Case):
    def child(self, body):
        self.put("watcher", VALID)
        self.put("kid", '[agent]\nid = "kid"\nextends = "watcher"\n' + body)

    def test_a_child_inherits_everything(self):
        self.child("")
        kid = schema.load("kid", self.dir)
        self.assertEqual(kid.lineage, ["watcher", "kid"])
        self.assertEqual((kid.skills, kid.grants, kid.deny, kid.budget), (["signals:read", "infra:status"], ["infra:restart"], ["infra:destroy"], {"usd_per_run": 1}))

    def test_a_child_may_narrow(self):
        self.child('[skills]\ndrop = ["infra:status"]\n[policy]\ngrants = []\npregrant = []\ndeny = ["infra:exec"]\nisolation = "fresh-context"\n[budget]\nusd_per_run = 0.5\n')
        kid = schema.load("kid", self.dir)
        self.assertEqual((kid.skills, kid.grants, kid.pregrant), (["signals:read"], [], []))
        self.assertEqual(kid.deny, ["infra:destroy", "infra:exec"], "denies accumulate")
        self.assertEqual(kid.budget["usd_per_run"], 0.5)

    def test_a_child_may_not_widen(self):
        for body, fragment in [
            ('[policy]\nscope = "write"\n', "wider than watcher's"),
            ('[policy]\ngrants = ["infra:restart", "infra:scale"]\n', "not among watcher's grants"),
            ('[policy]\npregrant = ["infra:restart@dev", "infra:restart@staging"]\n', "not pre-granted to watcher"),
            ('[budget]\nusd_per_run = 5\n', "above watcher's"),
            ('[skills]\ndrop = ["forge:read"]\n', "is not inherited"),
            ('[skills]\nuse = ["infra:destroy"]\n', "both used and denied"),
        ]:
            self.child(body)
            self.assertTrue(any(fragment in p for p in self.problems("kid")), fragment)

    def test_isolation_and_masking_cannot_be_relaxed(self):
        self.put("watcher", VALID.replace('deny = ["infra:destroy"]', 'deny = ["infra:destroy"]\nisolation = "fresh-context"\nmasking = "required"'))
        self.put("kid", '[agent]\nid = "kid"\nextends = "watcher"\n[policy]\nisolation = "shared"\nmasking = "off"\n')
        problems = self.problems("kid")
        self.assertTrue(any("isolation cannot be relaxed" in p for p in problems))
        self.assertTrue(any("masking cannot be turned off" in p for p in problems))

    def test_cycles_and_drop_without_parent(self):
        self.put("a", '[agent]\nid = "a"\nextends = "b"\n')
        self.put("b", '[agent]\nid = "b"\nextends = "a"\n')
        self.assertTrue(any("extends cycle" in p for p in self.problems("a")))
        self.put("watcher", VALID.replace('use = ["signals:read", "infra:status"]', 'use = ["signals:read", "infra:status"]\ndrop = ["signals:read"]'))
        self.assertTrue(any("only makes sense with agent.extends" in p for p in self.problems()))


class GenerateTests(Case):
    def test_bundle_has_what_a_headless_agent_needs(self):
        self.put("watcher", VALID)
        b = generate.bundle(schema.load("watcher", self.dir))
        self.assertEqual(b["profile"], "default")
        self.assertEqual(b["plugins"], ["infra", "log", "signals"])
        self.assertEqual(b["triggers"], {"events": ["alert.fired"], "loop": None, "schedule": None})
        self.assertEqual(b["tools"]["ask"], ["infra:restart"])
        self.assertEqual(b["tools"]["deny"], ["infra:destroy"])
        self.assertIn("signals:read", b["tools"]["allow"])
        self.assertNotIn("infra:restart", b["tools"]["allow"])
        self.assertEqual(b["budget"], {"usd_per_run": 1})
        self.assertEqual(b["escalation"], {"channel": "log:stdout"})

    def test_decide_table(self):
        self.put("watcher", VALID)
        b = generate.bundle(schema.load("watcher", self.dir))
        d = lambda *a, **k: generate.decide(b, *a, **k)[0]
        self.assertEqual(d("signals:read"), "allow")
        self.assertEqual(d("report:page"), "allow")
        self.assertEqual(d("infra:logs"), "deny", "a read that is not in skills")
        self.assertEqual(d("infra:destroy", "dev", "dev"), "deny")
        self.assertEqual(d("infra:scale", "dev", "dev"), "deny", "a write it may not even ask for")
        self.assertEqual(d("infra:restart", "main", "production"), "ask")
        self.assertEqual(d("infra:restart", "staging", "staging"), "ask")
        self.assertEqual(d("infra:restart", "dev", "dev"), "allow")
        self.assertEqual(d("infra:restart", "dev", "production"), "ask", "a pre-grant never covers production")
        self.assertEqual(d("infra:restart", "main", "production", ["infra:restart@main"]), "allow")
        self.assertEqual(d("infra:restart", "main", "production", ["infra:restart@other"]), "ask")
        self.assertEqual(d("infra:destroy", "main", "production", ["infra:destroy@main"]), "deny", "deny wins over a grant")

    def test_render_is_deterministic_and_complete(self):
        self.copy_shipped()
        for agent_id in schema.list_ids(self.dir):
            agent = schema.load(agent_id, self.dir)
            files = generate.render(agent)
            self.assertEqual(files, generate.render(schema.load(agent_id, self.dir)))
            self.assertEqual(sorted(files), [f"{agent_id}/headless.json", f"{agent_id}/router.json", f"{agent_id}/subagent.md"])
            sub = files[f"{agent_id}/subagent.md"]
            self.assertTrue(sub.startswith(f"---\nname: {agent_id}\n"))
            self.assertIn("tools: Read, Grep, Glob\n", sub, "a read-only agent gets no edit tools")
            self.assertEqual(json.loads(files[f"{agent_id}/headless.json"])["kind"], "agent.headless")
        out = Path(self._tmp.name) / "out"
        written = generate.write(schema.load("on-call", self.dir), out)
        self.assertEqual(len(written), 3)
        self.assertTrue((out / "on-call/headless.json").exists())


class ShippedAgentTests(unittest.TestCase):
    def test_three_agents_ship_and_validate(self):
        self.assertEqual(schema.list_ids(SHIPPED), ["improvement-advisor", "on-call", "self-reviewer"])
        for agent_id in schema.list_ids(SHIPPED):
            schema.load(agent_id, SHIPPED)

    def test_each_passes_its_scenarios_against_the_fake_model(self):
        for agent_id, count in [("on-call", 6), ("improvement-advisor", 4), ("self-reviewer", 3)]:
            report = simulate.test_agent(agent_id, SHIPPED)
            self.assertTrue(report["ok"], report)
            self.assertEqual((report["passed"], report["failed"], report["stub"]), (count, 0, 0))

    def test_role_limits(self):
        on_call = generate.bundle(schema.load("on-call", SHIPPED))
        self.assertEqual(on_call["policy"]["scope"], "read-only")
        self.assertTrue(all(not schema.is_write(t) for t in on_call["tools"]["allow"]))
        self.assertIn("incident:close", on_call["tools"]["deny"])
        self.assertEqual(on_call["triggers"]["loop"], "loops/on-call-sentinel.json")
        advisor = generate.bundle(schema.load("improvement-advisor", SHIPPED))
        self.assertEqual((advisor["policy"]["masking"], advisor["tools"]["ask"]), ("required", []))
        self.assertIn("mask", advisor["plugins"])
        reviewer = generate.bundle(schema.load("self-reviewer", SHIPPED))
        self.assertEqual(reviewer["policy"]["isolation"], "fresh-context")
        self.assertTrue({"forge:merge", "forge:approve"} <= set(reviewer["tools"]["deny"]))
        self.assertEqual(reviewer["report"]["status_context"], "rita/review")


class SimulateTests(Case):
    def setUp(self):
        super().setUp()
        self.copy_shipped()

    def edit(self, rel, old, new):
        path = self.dir / rel
        text = path.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new))

    def failures(self, agent_id):
        report = simulate.test_agent(agent_id, self.dir)
        self.assertFalse(report["ok"])
        return [f for r in report["results"] for f in r["failures"]]

    def test_seeded_wrong_expectation_fails(self):
        self.edit("scenarios/on-call.toml", 'outcome = "asked"\nallowed', 'outcome = "acted"\nallowed')
        self.assertTrue(any("outcome: expected 'acted', got 'asked'" in f for f in self.failures("on-call")))

    def test_seeded_definition_without_the_pregrant_fails_the_dev_restart_scenario(self):
        self.edit("on-call.toml", 'pregrant = ["infra:restart@dev"]', "pregrant = []")
        self.assertTrue(any("executed: expected ['infra:restart@dev'], got []" in f for f in self.failures("on-call")))

    def test_seeded_definition_that_drops_a_deny_fails_the_denied_scenario(self):
        self.edit("on-call.toml", '"infra:destroy", ', "")
        self.edit("on-call.toml", 'grants = ["infra:restart", "infra:rollback"]', 'grants = ["infra:restart", "infra:rollback", "infra:destroy"]')
        self.assertTrue(any(f.startswith("denied:") for f in self.failures("on-call")))

    def test_seeded_unmasked_feedback_is_caught(self):
        agent = schema.load("improvement-advisor", self.dir)
        agent.masking = "off"  # not reachable through a valid definition; forced here to see the check fail
        scenario = simulate.load_scenarios(self.dir, agent)[0]
        record = simulate.run(agent, scenario, self.dir)
        self.assertTrue(any("pat@example.com" in f for f in simulate.check(record, scenario["expect"])))

    def test_budget_stops_the_run(self):
        self.edit("on-call.toml", "usd_per_run = 0.5", "usd_per_run = 0.03")
        agent = schema.load("on-call", self.dir)
        record = simulate.run(agent, simulate.load_scenarios(self.dir, agent)[0], self.dir)
        self.assertEqual((record["outcome"], record["turns"]), ("budget_exhausted", 3))
        self.assertLessEqual(record["spend_usd"], 0.03)
        self.edit("on-call.toml", "max_turns = 30", "max_turns = 2")
        agent = schema.load("on-call", self.dir)
        record = simulate.run(agent, simulate.load_scenarios(self.dir, agent)[0], self.dir)
        self.assertEqual((record["outcome"], record["turns"]), ("budget_exhausted", 2))

    def test_a_trigger_the_agent_does_not_have_is_refused(self):
        agent = schema.load("self-reviewer", self.dir)
        record = simulate.run(agent, {"name": "x", "trigger": "alert.fired", "step": [{"tool": "review:run"}]}, self.dir)
        self.assertEqual(record["outcome"], "refused")
        self.assertEqual(record["allowed"], [])

    def test_an_invalid_definition_or_no_scenarios_is_not_a_pass(self):
        (self.dir / "scenarios/on-call.toml").unlink()
        report = simulate.test_agent("on-call", self.dir)
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"]["code"], "no_scenarios")
        self.edit("self-reviewer.toml", 'isolation = "fresh-context"', 'isolation = "shared"')
        report = simulate.test_agent("self-reviewer", self.dir)
        self.assertEqual((report["ok"], report["error"]["code"]), (False, "invalid_definition"))

    def test_a_scenario_with_no_expectation_or_bad_fixture_fails(self):
        self.assertTrue(simulate.check({"reason": "", "model_saw": []}, {}))
        self.edit("scenarios/improvement-advisor.toml", 'feedback = "fixtures/feedback-neutral.json"', 'feedback = "../../etc/passwd"')
        self.assertTrue(any("inside the agents directory" in f for f in self.failures("improvement-advisor")))


class ScaffoldTests(Case):
    def setUp(self):
        super().setUp()
        self.copy_shipped()

    def test_new_from_an_existing_agent(self):
        written = scaffold.new("billing-sre", "on-call", self.dir, skill=True)
        self.assertEqual([p.relative_to(self.dir).as_posix() for p in written],
                         ["billing-sre.toml", "scenarios/billing-sre.toml", "skills/billing-sre/SKILL.md"])
        kid = schema.load("billing-sre", self.dir)
        parent = schema.load("on-call", self.dir)
        self.assertEqual(kid.lineage, ["on-call", "billing-sre"])
        self.assertEqual((kid.scope, kid.grants, kid.deny, kid.budget), (parent.scope, parent.grants, sorted(parent.deny), parent.budget))
        # It inherits the parent's scenarios, which pass; its own stub is reported and not counted.
        report = simulate.test_agent("billing-sre", self.dir)
        self.assertEqual((report["ok"], report["passed"], report["stub"]), (True, 6, 1))
        self.assertEqual(generate.bundle(kid)["id"], "billing-sre")

    def test_new_from_the_bare_template_is_valid_but_only_a_stub_is_not_a_pass(self):
        scaffold.new("log-watcher", scaffold.TEMPLATE, self.dir)
        agent = schema.load("log-watcher", self.dir)
        self.assertEqual((agent.scope, agent.extends), ("read-only", None))
        report = simulate.test_agent("log-watcher", self.dir)
        self.assertEqual((report["ok"], report["passed"], report["stub"]), (False, 0, 1))

    def test_refusals_write_nothing(self):
        before = sorted(p.as_posix() for p in self.dir.rglob("*"))
        for agent_id, source in [("on-call", "on-call"), ("Bad Id", "on-call"), ("template", "on-call"), ("new-one", "ghost"), ("../x", "on-call")]:
            with self.assertRaises(scaffold.ScaffoldError, msg=(agent_id, source)):
                scaffold.new(agent_id, source, self.dir)
        self.assertEqual(sorted(p.as_posix() for p in self.dir.rglob("*")), before)


class FormatTests(unittest.TestCase):
    def signals(self):
        return json.loads((SHIPPED / "fixtures/signals-error-spike.json").read_text())

    def feedback(self):
        return json.loads((SHIPPED / "fixtures/feedback-neutral.json").read_text())

    def test_triage_orders_worst_first_with_evidence_and_deploys(self):
        groups = signals.triage(self.signals())
        self.assertEqual([(g["service"], g["target"], g["severity"]) for g in groups],
                         [("checkout", "main", "critical"), ("checkout", "dev", "warning"), ("search", "main", "info")])
        self.assertEqual((groups[0]["evidence"], groups[0]["deploys"], groups[0]["needs_attention"]), (["sig-2", "sig-3"], ["sig-1"], True))
        self.assertFalse(groups[2]["needs_attention"])

    def test_signals_validation_failures(self):
        for change, fragment in [({"kind": "nope"}, "kind must be"), ({"severity": "meh"}, "severity must be"), ({"value": "high"}, "value must be a number"),
                                 ({"id": "sig-1"}, "repeated"), ({"service": ""}, "service is required")]:
            doc = self.signals()
            doc["items"][1].update(change)
            with self.assertRaises(signals.FormatError) as ctx:
                signals.validate_signals(doc)
            self.assertIn(fragment, str(ctx.exception))
        for doc in [{}, {"v": 2, "kind": "signals"}, {"v": 1, "kind": "signals", "source": "x"}, {"v": 1, "kind": "feedback", "source": "x", "items": []}]:
            with self.assertRaises(signals.FormatError):
                signals.validate_signals(doc)

    def test_feedback_validation_failures(self):
        for change, fragment in [({"channel": "tweet"}, "channel must be"), ({"rating": 9}, "rating must be"), ({"tags": "checkout"}, "tags must be"), ({"text": ""}, "text is required")]:
            doc = self.feedback()
            doc["items"][0].update(change)
            with self.assertRaises(signals.FormatError) as ctx:
                signals.validate_feedback(doc)
            self.assertIn(fragment, str(ctx.exception))

    def test_ranking_is_stable_and_carries_evidence(self):
        ranked = signals.rank_feedback(self.feedback())
        self.assertEqual([(r["rank"], r["theme"], r["score"]) for r in ranked],
                         [(1, "checkout", 8), (2, "search", 4), (3, "dashboard", 2), (4, "page:/cart", 2)])
        self.assertEqual(ranked[0]["evidence"], ["fb-1", "fb-2", "fb-3"])
        self.assertEqual(sum(len(r["evidence"]) for r in ranked), 7, "no item is dropped")

    def test_masking_removes_identity_and_keeps_a_stable_pseudonym(self):
        masked = signals.mask_feedback(self.feedback())
        text = json.dumps(masked)
        for raw in ["pat@example.com", "sam@example.com", "555 010 0199", "u-1001"]:
            self.assertNotIn(raw, text)
        self.assertIn("[email]", masked["items"][0]["text"])
        self.assertIn("[phone]", masked["items"][1]["text"])
        self.assertEqual(masked["items"][0]["user"], signals.mask_feedback(self.feedback())["items"][0]["user"])
        self.assertTrue(masked["masked"])

    def test_hotjar_stub_is_a_stub_and_maps_to_the_neutral_format(self):
        self.assertTrue(hotjar_stub.STUB)
        with self.assertRaises(NotImplementedError):
            hotjar_stub.fetch("site")
        doc = hotjar_stub.to_neutral(json.loads((SHIPPED / "fixtures/feedback-hotjar-stub-export.json").read_text()))
        self.assertEqual((doc["kind"], doc["source"], len(doc["items"])), ("feedback", "hotjar-stub", 3))
        self.assertEqual([(i["channel"], i.get("rating")) for i in doc["items"]], [("survey", 1), ("survey", 2), ("replay", None)])
        for bad in [{}, {"responses": [1]}, {"responses": [{"kind": "poll"}]}, {"responses": [{"kind": "survey", "response_id": "1"}]}]:
            with self.assertRaises(signals.FormatError):
                hotjar_stub.to_neutral(bad)


class CliAndWireTests(Case):
    def setUp(self):
        super().setUp()
        self.copy_shipped()

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--agents-dir", str(self.dir), *argv])
        return code, out.getvalue() + err.getvalue()

    def test_cli_exit_codes(self):
        self.assertEqual(self.cli("validate")[0], 0)
        self.assertEqual(self.cli("test", "on-call")[0], 0)
        code, out = self.cli("new", "billing-sre", "--from", "on-call")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.cli("new", "billing-sre", "--from", "on-call")[0], 1)
        self.assertEqual(self.cli("test", "billing-sre")[0], 0)
        self.assertEqual(json.loads(self.cli("generate", "billing-sre")[1])["lineage"], ["on-call", "billing-sre"])
        (self.dir / "on-call.toml").write_text((self.dir / "on-call.toml").read_text().replace("usd_per_day = 5", "usd_per_day = -5"))
        code, out = self.cli("validate")
        self.assertEqual(code, 1)
        self.assertIn("INVALID  on-call", out)
        self.assertIn("INVALID  billing-sre", out, "a child of an invalid parent is invalid")
        self.assertEqual(self.cli("test", "on-call")[0], 1)
        self.assertEqual(self.cli("generate", "on-call")[0], 1)

    def ask(self, action, config=None, **args):
        return rita.simulate_invoke(action, args, config={"agents_dir": str(self.dir), "state_dir": str(self.dir / "state"), **(config or {})})

    def test_seeded_red_a_page_must_cite_signals_it_was_given(self):
        base = {"allowed": [], "asked": [], "denied": [], "executed": [], "proposals": [], "findings": [], "model_saw": [],
                "outcome": "paged", "reason": "", "spend_usd": 0.0, "signal_ids": ["m-1", "m-2"]}
        expect = {"outcome": "paged", "page_evidence_from_input": True, "pages": 1}
        good = {**base, "pages": [{"channel": "c", "evidence": ["m-2"]}]}
        self.assertEqual(simulate.check(good, expect), [])
        made_up = {**base, "pages": [{"channel": "c", "evidence": ["m-2", "m-9"]}]}
        self.assertIn("m-9", " ".join(simulate.check(made_up, expect)))
        none = {**base, "pages": [{"channel": "c"}]}
        self.assertIn("cites no evidence", " ".join(simulate.check(none, expect)))
        self.assertIn("pages: expected 1, got 0", " ".join(simulate.check({**base, "pages": []}, expect)))

    def test_plugin_actions_through_the_sdk(self):
        ask = self.ask
        self.assertEqual([a["id"] for a in ask("list")["result"]["agents"]], ["improvement-advisor", "on-call", "self-reviewer"])
        self.assertTrue(ask("validate", id="on-call")["result"]["valid"])
        self.assertEqual(ask("generate", id="on-call")["result"]["bundle"]["escalation"]["channel"], "slack:#on-call")
        self.assertTrue(ask("test", id="improvement-advisor")["result"]["ok"])
        self.assertEqual(ask("new", id="db-sre", **{"from": "on-call"})["result"]["from"], "on-call")
        self.assertEqual(ask("new", id="db-sre", **{"from": "on-call"})["error"]["code"], "scaffold_refused")
        bad = ask("validate", id="nobody")["error"]
        self.assertEqual(bad["code"], "invalid_definition")
        self.assertIn("no definition at nobody.toml", bad["message"])
        self.assertEqual(ask("validate")["error"]["code"], "bad_args")
        self.assertEqual(ask("erase", id="x")["error"]["code"], "unknown_action")

    def test_seeded_red_the_caller_cannot_choose_where_files_go(self):
        for key in ("agents_dir", "state_dir", "out_dir"):
            reply = self.ask("new", id="x-sre", **{key: "/tmp/elsewhere"})
            self.assertEqual(reply["error"]["code"], "bad_args", key)
        self.assertFalse((self.dir / "x-sre.toml").exists())

    def test_seeded_red_a_failing_agent_test_is_an_error_reply(self):
        (self.dir / "on-call.toml").write_text((self.dir / "on-call.toml").read_text().replace("usd_per_day = 5", "usd_per_day = -5"))
        self.assertEqual(self.ask("test", id="on-call")["error"]["code"], "test_failed")
        # A scaffolded agent has only a stub scenario: it ran, it proves nothing, it is not a pass.
        self.ask("new", id="fresh")
        reply = self.ask("test", id="fresh")
        self.assertEqual(reply["error"]["code"], "test_failed")
        self.assertIn("1 stub", reply["error"]["message"])

    def test_start_stop_list(self):
        started = self.ask("start", id="on-call")["result"]
        self.assertEqual((started["state"], started["already"]), ("registered", False))
        self.assertIn("supervisor", started["runner"])
        self.assertEqual(started["run"]["backend"], "fake")
        self.assertTrue(started["instance"])
        self.assertTrue(all(Path(p).is_file() for p in started["bundle"]))
        self.assertTrue(self.ask("start", id="on-call")["result"]["already"])
        states = {a["id"]: a["state"] for a in self.ask("list")["result"]["agents"]}
        self.assertEqual(states, {"improvement-advisor": "stopped", "on-call": "registered", "self-reviewer": "stopped"})
        self.assertEqual(self.ask("stop", id="on-call")["result"]["state"], "stopped")
        self.assertEqual(self.ask("stop", id="on-call")["error"]["code"], "registry")
        # Seeded red: an invalid definition is never started.
        (self.dir / "on-call.toml").write_text((self.dir / "on-call.toml").read_text().replace("usd_per_day = 5", "usd_per_day = -5"))
        self.assertEqual(self.ask("start", id="on-call")["error"]["code"], "invalid_definition")
        self.assertEqual({a["id"]: (a["valid"], a["state"]) for a in self.ask("list")["result"]["agents"]}["on-call"], (False, "stopped"))

    def test_cli_start_stop_list(self):
        state = str(self.dir / "state")
        self.assertEqual(self.cli("start", "on-call")[0], 1, "start without a state directory is refused")
        self.assertEqual(self.cli("--state-dir", state, "start", "on-call")[0], 0)
        code, out = self.cli("--state-dir", state, "list")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"on-call\s+valid\s+registered")
        self.assertRegex(out, r"improvement-advisor\s+valid\s+stopped")
        self.assertEqual(self.cli("--state-dir", state, "stop", "on-call")[0], 0)
        self.assertEqual(self.cli("--state-dir", state, "stop", "on-call")[0], 1)

    def test_stdio_process_uses_the_shipped_agents_by_default(self):
        lines = '{"v":1,"id":"1","invoke":"test","args":{"id":"on-call"}}\n'
        proc = subprocess.Popen([sys.executable, "main.py"], cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                env={**os.environ, "PYTHONPATH": str(SDK)})
        proc.stdin.write(lines)
        proc.stdin.flush()
        reply = None
        for line in proc.stdout:  # answer the plugin's api calls as a core with nothing configured would
            msg = json.loads(line)
            if "api" not in msg:
                reply = msg
                break
            proc.stdin.write(json.dumps({"api_reply": msg["id"], "ok": True, "value": None}) + "\n")
            proc.stdin.flush()
        proc.stdin.close()
        proc.wait(timeout=10)
        proc.stdout.close()
        self.assertEqual((reply["id"], reply["result"]["ok"], reply["result"]["agent"]), ("1", True, "on-call"))
        self.assertNotIn("ok", reply)


if __name__ == "__main__":
    unittest.main()
