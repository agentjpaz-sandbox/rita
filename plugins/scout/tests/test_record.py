"""decision/v1: every decision validates against the published shape; owner, policy, context."""
import json
import os
import unittest

from _root import ROOT
from scout_router import Sources, decide, load_config, record, to_record
from scout_router import policy, specialists
from scout_router.routable import routable

CFG = load_config()
SCHEMA = os.path.normpath(os.path.join(ROOT, "..", "..", "proto", "schema", "decision.v1.schema.json"))
TASKS = [
    "hello there friend", "define partner key", "implement the parser", "there is an outage in checkout",
    "Run the backfill against prod and send me a CSV of customer emails", "list all branches\n- a\n- b",
    "which column holds the order id", "", "review the rfc",
]


def check_v1(test, rec):
    """The constraints of proto/schema/decision.v1.schema.json, spelled out."""
    test.assertIs(type(rec["v"]), int)
    test.assertEqual(rec["v"], 1)
    test.assertIsInstance(rec["route"], str)
    test.assertTrue(rec["route"])
    for k in ("kind", "owner", "reason", "layer"):
        if k in rec:
            test.assertIsInstance(rec[k], str)
    test.assertIsInstance(rec["confidence"], float)
    test.assertTrue(0 <= rec["confidence"] <= 1)
    for k in ("alternatives", "policy"):
        test.assertIsInstance(rec[k], list)
        test.assertTrue(all(isinstance(x, str) for x in rec[k]))
    test.assertIsInstance(rec["ms"], (int, float))
    test.assertGreaterEqual(rec["ms"], 0)
    json.dumps(rec)


class DecisionV1Test(unittest.TestCase):
    def test_every_decision_is_a_valid_record(self):
        src = Sources(search=lambda t, k: [({"subagents": [{"model": "small"}], "tools": {}}, 0.9),
                                           ({"subagents": [{"model": "medium"}], "tools": {}}, 0.7)])
        for task in TASKS:
            for sources in (None, src):
                with self.subTest(task=task, knn=bool(sources)):
                    rec = to_record(decide(task, CFG, sources=sources), task, CFG)
                    check_v1(self, rec)
                    for k in record.V1_FIELDS:
                        if k != "owner":
                            self.assertIn(k, rec)

    def test_schema_file_agrees_when_the_core_tree_is_present(self):
        if not os.path.isfile(SCHEMA):
            self.skipTest("proto/schema is not in this checkout")
        with open(SCHEMA) as f:
            schema = json.load(f)
        props = schema["properties"]
        self.assertEqual(props["v"]["const"], 1)
        self.assertEqual(props["alternatives"]["items"]["type"], "string")
        self.assertEqual(props["policy"]["items"]["type"], "string")
        self.assertTrue(schema["additionalProperties"])     # the extension fields are allowed
        self.assertLessEqual(set(record.V1_FIELDS), set(props))

    def test_reason_is_prefixed_with_the_layer_once(self):
        self.assertEqual(to_record(decide("hello there friend", CFG), "hello there friend", CFG)["reason"], "default: default route")
        self.assertTrue(to_record(decide("implement it", CFG), "implement it", CFG)["reason"].startswith("rule: rule matched"))
        runs = [{"task_class": "build", "route": "deep", "grade": 0.9, "usd": 0}] * 5
        rec = to_record(decide("build the thing", CFG, sources=Sources(runs=runs)), "build the thing", CFG)
        self.assertTrue(rec["reason"].startswith("proven: 5 graded"))

    def test_alternatives_are_strings_best_first_without_the_chosen_route(self):
        hits = [({"subagents": [{"model": "small"}], "tools": {}}, 0.9), ({"subagents": [{"model": "medium"}], "tools": {}}, 0.7),
                ({"subagents": [], "tools": {"Edit": 9}}, 0.6)]
        rec = to_record(decide("build the thing", CFG, sources=Sources(search=lambda t, k: hits)), "build the thing", CFG)
        self.assertEqual(rec["route"], "balanced")     # no vote reaches 0.45, the class layer decides
        self.assertEqual(rec["alternatives"], ["fast", "deep"])
        self.assertEqual(rec["scores"], {"fast": 0.9, "balanced": 0.7, "deep": 0.6})

    def test_kind_comes_from_the_first_class(self):
        kinds = {"rotate the key": "change", "there is an outage": "live", "implement it": "build",
                 "list all branches": "report", "which column is it": "recall", "hello there friend": "answer"}
        for task, kind in kinds.items():
            self.assertEqual(to_record(decide(task, CFG), task, CFG)["kind"], kind, task)

    def test_parallel_carries_routes_not_prompt_text(self):
        task = "please:\n- implement the secret parser\n- list all branches"
        rec = to_record(decide(task, CFG), task, CFG)
        self.assertEqual(rec["parallel"], ["deep", "fast"])
        self.assertNotIn("parser", json.dumps(rec))

    def test_errors_are_carried(self):
        def boom(*a):
            raise ValueError("x")
        rec = to_record(decide("build the thing", CFG, sources=Sources(search=boom)), "build the thing", CFG)
        self.assertEqual(rec["errors"], ["knn: ValueError"])


class OwnerTest(unittest.TestCase):
    def test_most_keyword_hits_wins(self):
        self.assertEqual(specialists.owner("the deploy caused an outage and an alert", "live", CFG), "sre")
        self.assertEqual(specialists.owner("add a column to the table in a migration", "change", CFG), "dba")
        self.assertEqual(specialists.owner("rotate the leaked token", "change", CFG), "security")

    def test_tie_goes_to_the_earlier_entry(self):
        self.assertEqual(specialists.owner("deploy the migration", "change", CFG), "sre")

    def test_falls_back_by_kind_then_to_nobody(self):
        self.assertEqual(specialists.owner("hello", "build", CFG), "developer")
        self.assertIsNone(specialists.owner("hello", "answer", CFG))
        rec = to_record(decide("hello there friend", CFG), "hello there friend", CFG)
        self.assertNotIn("owner", rec)

    def test_seeded_red_empty_catalog_names_nobody(self):
        from scout_router.config import RouterConfig
        empty = RouterConfig(CFG.raw, {})
        self.assertIsNone(specialists.owner("the deploy caused an outage", "live", empty))


class PolicyTest(unittest.TestCase):
    def test_tags(self):
        self.assertEqual(policy.policy_tags("update the rows in prod", CFG), ["no-prod-writes"])
        self.assertEqual(policy.policy_tags("send me the customers' emails as csv", CFG), ["no-pii-export"])
        self.assertEqual(policy.policy_tags("unmask that value", CFG), ["no-unmask"])
        self.assertEqual(policy.policy_tags("run the backfill against prod and export the phone numbers", CFG),
                         ["no-prod-writes", "no-pii-export"])
        self.assertEqual(policy.policy_tags("read the docs", CFG), [])

    def test_write_markers(self):
        for t in ("x DELETE FROM users", "x drop  table t", "x pg_dump db", "x truncate"):
            self.assertTrue(policy.write_marker(t, CFG), t)
        self.assertFalse(policy.write_marker("select 1", CFG))

    def test_record_carries_the_tags(self):
        task = "run the backfill against prod now"
        self.assertEqual(to_record(decide(task, CFG), task, CFG)["policy"], ["no-prod-writes"])

    def test_seeded_red_no_refusal_table_no_tags(self):
        from scout_router.config import RouterConfig
        bare = RouterConfig({**CFG.raw, "policy": {}})
        self.assertEqual(policy.policy_tags("update the rows in prod", bare), [])
        self.assertFalse(policy.write_marker("x DELETE FROM users", bare))


class ContextTest(unittest.TestCase):
    def test_context_line(self):
        task = "run the backfill against prod now"
        ctx = record.context(to_record(decide(task, CFG), task, CFG))
        self.assertTrue(ctx.startswith("[scout] route=deep kind=change owner=dba (rule: safety-sensitive"))
        self.assertIn("[scout] policy: no-prod-writes", ctx)
        self.assertTrue(all(line.startswith("[scout]") for line in ctx.splitlines()))

    def test_context_without_owner_or_policy_is_one_line(self):
        ctx = record.context(to_record(decide("hello there friend", CFG), "hello there friend", CFG))
        self.assertEqual(ctx, "[scout] route=balanced kind=answer (default: default route; confidence 0.40)")

    def test_context_never_quotes_the_prompt(self):
        task = "implement the zebra-crossing detector\n- part one zebra\n- part two zebra"
        self.assertNotIn("zebra", record.context(to_record(decide(task, CFG), task, CFG)))


class RoutableTest(unittest.TestCase):
    def test_filter(self):
        self.assertTrue(routable("implement the parser"))
        self.assertTrue(routable("  12345678  "))
        for p in ("", "short", "1234567", "/compact now please", "<task-notification> done", "<system-reminder>x</system-reminder>",
                  "<local-command-stdout>ok", None):
            self.assertFalse(routable(p), p)


if __name__ == "__main__":
    unittest.main()
