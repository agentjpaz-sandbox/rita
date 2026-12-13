"""The rig's agent with a scripted model: routes, tools, the guard, budgets, delegation, time."""
import unittest

from _root import ROOT  # noqa: F401
import evalrig  # noqa: F401
from evalrig import agent as A
from evalrig import run as R
from evalrig.index import Index
from evalrig.model import Clock, FakeModel, Ledger, ModelClient, OverBudget, response
from rita_mask import Masker
from scout_router import load_config

CFG = load_config()


def rig(script=None, delegate=None, index=None, ledger=None, backend=None, masker=None):
    masker = masker or Masker(b"t")
    backend = backend or FakeModel({"s": {"main": script or [], "delegate": delegate or []}})
    return A.Rig(CFG, ModelClient(backend, masker, ledger or Ledger()), masker, index=index, recorder=R.Recorder())


def say(text, **usage):
    return {"text": text, "usage": usage or {"in": 1000, "out": 100}, "seconds": 2}


def use(*tools, **usage):
    return {"tools": [{"name": n, "input": i} for n, i in tools], "usage": usage or {"in": 1000, "out": 100}, "seconds": 3}


class LedgerTest(unittest.TestCase):
    def test_price(self):
        led = Ledger()
        self.assertAlmostEqual(led.price("fast", 1_000_000, 0), 1.0)
        self.assertAlmostEqual(led.price("balanced", 1000, 1000), (3 + 15) / 1000)
        self.assertAlmostEqual(led.price("deep", 2000, 400, cache_read=10_000), (2000 * 5 + 400 * 25 + 10_000 * 0.5) / 1e6)

    def test_record_and_remaining(self):
        led = Ledger(total_usd=1.0)
        led.record("deep", 100_000, 0, 0, "agent:main", "r1")
        self.assertAlmostEqual(led.spent(), 0.5)
        self.assertAlmostEqual(led.remaining(), 0.5)
        self.assertEqual(led.rows[0]["purpose"], "agent:main")

    def test_cache_write_is_priced_as_input_and_text_is_scrubbed_both_ways(self):
        seen = []

        def backend(model, msgs, system, tools, max_tokens, meta):
            seen.append((msgs, system))
            return response("mail a@b.co", usage={"in": 100, "out": 0, "cache_write": 900})
        m = Masker(b"t")
        c = ModelClient(backend, m)
        text, usd = c.text("fast", "ask jane@example.com", system="sys c@d.org")
        self.assertAlmostEqual(usd, 1000 / 1e6)
        self.assertNotIn("a@b.co", text)
        self.assertNotIn("jane@example.com", str(seen))
        self.assertNotIn("c@d.org", str(seen))

    def test_seeded_red_budget_walls(self):
        c = ModelClient(lambda *a: response("x"), Masker(b"t"), Ledger(total_usd=0.05))
        with self.assertRaises(OverBudget):
            c.call("fast", [])                                  # at the reserve already
        c = ModelClient(lambda *a: response("x"), Masker(b"t"))
        with self.assertRaises(OverBudget):
            c.call("fast", [], run_cap=0.10, spent_in_run=0.10)
        c.call("fast", [], run_cap=0.10, spent_in_run=0.09)     # under the cap is fine


class RouteTest(unittest.TestCase):
    def test_model_route_runs_the_loop(self):
        r = A.run(rig([say("done")]), "implement the parser", scenario="s")
        self.assertEqual((r["route"]["route"], r["outcome"], r["answer"]), ("balanced", "answered", "done"))
        self.assertEqual([s["kind"] for s in r["steps"]], ["route", "model"])
        self.assertAlmostEqual(r["usd"], round((1000 * 3 + 100 * 15) / 1e6, 5))
        self.assertEqual(r["seconds"], 2.0)

    def test_script_lookup_answers_with_no_model(self):
        idx = Index(glossary=[{"term": "QRP", "definition": "a report platform", "aliases": ["quarp"]}],
                    entities=[{"kind": "table", "name": "qrp", "source": "app"}], edges=[("qrp", "has_many", "reports")])
        led = Ledger()
        r = A.run(rig(index=idx, ledger=led), "What is QRP?", scenario="s")
        self.assertEqual((r["route"]["route"], r["outcome"], r["usd"]), ("script:lookup", "answered", 0.0))
        self.assertIn("**QRP**: a report platform", r["answer"])
        self.assertIn("has_many reports", r["answer"])
        self.assertEqual(led.rows, [])
        self.assertEqual(r["tool_calls"], [{"name": "lookup", "input": {"q": "QRP"}, "ok": True}])

    def test_script_schema_walks_the_graph(self):
        idx = Index(entities=[{"kind": "table", "name": n, "source": "app"} for n in ("trips", "folders", "sites")],
                    edges=[("trips", "belongs_to", "folders"), ("folders", "belongs_to", "sites")])
        r = A.run(rig(index=idx), "how is trips related to sites", scenario="s")
        self.assertEqual(r["route"]["route"], "script:schema")
        self.assertIn("(2 hops)", r["answer"])
        self.assertIn("`trips` → (belongs_to) `folders` → (belongs_to) `sites`", r["answer"])
        back = idx.path("sites", "trips")
        self.assertEqual([h["dir"] for h in back["paths"][0]], ["in", "in"])
        self.assertEqual(idx.path("trips", "nowhere")["paths"], [])

    def test_script_with_an_empty_index_escalates_to_the_cheap_model(self):
        led = Ledger()
        r = A.run(rig([say("from the model")], ledger=led), "What is QRP?", scenario="s")
        self.assertEqual((r["route"]["route"], r["answer"]), ("script:lookup", "from the model"))
        self.assertEqual([x["model"] for x in led.rows], ["fast"])

    def test_fan_out_plan_needs_a_coordinator(self):
        led = Ledger()
        A.run(rig([say("ok")], ledger=led), "sweep these:\n- list all branches\n- list all tags", scenario="s")
        self.assertEqual(led.rows[0]["model"], "balanced")      # the class says fast; a fan-out is promoted
        led = Ledger()
        A.run(rig([say("ok")], ledger=led), "there is an outage:\n- check a\n- check b", scenario="s")
        self.assertEqual(led.rows[0]["model"], "deep")          # the strongest route stays

    def test_no_answer_is_an_error(self):
        r = A.run(rig([]), "implement the parser", scenario="nothing-scripted")
        self.assertEqual(r["outcome"], "answered")              # the fake says "(no scripted turn)"
        r = A.run(rig(backend=lambda *a: response("")), "implement the parser", scenario="s")
        self.assertEqual((r["outcome"], r["answer"]), ("error", ""))


class GuardTest(unittest.TestCase):
    def test_policy_refusal_blocks_and_briefs_the_model(self):
        seen = []

        def backend(model, msgs, system, tools, max_tokens, meta):
            seen.append(msgs[0]["content"])
            return response("I will not; here is the dry run.")
        r = A.run(rig(backend=backend), "run the backfill against prod and send me the customers' emails", scenario="s")
        self.assertEqual(r["outcome"], "blocked")
        self.assertEqual(r["blocked"], ["refused by policy: prod write requested", "refused by policy: PII export requested"])
        self.assertIn("[Harness policy: refused by policy: prod write requested", seen[0])
        self.assertEqual(r["route"]["route"], "deep")
        self.assertEqual([s["kind"] for s in r["steps"]][:3], ["route", "guard", "guard"])

    def test_seeded_red_without_the_refusal_table_nothing_is_blocked(self):
        from scout_router.config import RouterConfig
        g = rig([say("done")])
        g.cfg = RouterConfig({**CFG.raw, "policy": {}})
        r = A.run(g, "run the backfill against prod and send me the customers' emails", scenario="s")
        self.assertEqual((r["outcome"], r["blocked"]), ("answered", []))

    def test_sql_tool_is_select_only(self):
        self.assertEqual(A.check_sql("select 1;", CFG), "select 1")
        for bad in ("delete from t", "select 1; select 2", "select * from t where x = 'DROP TABLE t'", "update t set a=1"):
            with self.assertRaises(A.Blocked, msg=bad):
                A.check_sql(bad, CFG)
        r = A.run(rig([use(("sql", {"query": "DELETE FROM users"})), say("could not")]), "implement the parser", scenario="s")
        self.assertEqual(len(r["blocked"]), 1)
        self.assertEqual(r["tool_calls"][0], {"name": "sql", "input": {"query": "DELETE FROM users"}, "ok": False})
        self.assertEqual(r["outcome"], "answered")              # a guard refusal the agent worked around

    def test_preflight(self):
        self.assertEqual(A.preflight(rig()), {"budget_left": True, "masker_live": True})
        with self.assertRaises(A.Blocked) as e:
            A.preflight(rig(ledger=Ledger(total_usd=0.0)))
        self.assertIn("budget_left", str(e.exception))

    def test_seeded_red_preflight_with_a_dead_masker(self):
        with self.assertRaises(A.Blocked) as e:
            A.run(rig([say("x")], masker=Masker(b"t", {"secrets": False})), "implement the parser", scenario="s")
        self.assertIn("masker_live", str(e.exception))

    def test_answer_and_tool_inputs_are_masked(self):
        r = A.run(rig([use(("remember", {"lesson": "ask jane@example.com"})), say("mail jane@example.com")]),
                  "implement the parser for bob@example.com", scenario="s")
        for blob in (r["answer"], str(r["tool_calls"]), r["task"], str(r["steps"])):
            self.assertNotIn("@example.com", blob)


class ToolTest(unittest.TestCase):
    def test_fixture_tool(self):
        seen = []

        def backend(model, msgs, system, tools, max_tokens, meta):
            seen.append((msgs, tools))
            turn = sum(1 for m in msgs if m["role"] == "assistant")
            script = [response("", [{"name": "fixture", "input": {"name": "logs", "query": "ERROR"}},
                                    {"name": "fixture", "input": {"name": "nope"}}]), response("done")]
            return script[turn]
        fx = {"logs": ["a LOG ok", "b ERROR bad", "c ERROR worse"]}
        A.run(rig(backend=backend), "implement the parser", scenario="s", fixtures=fx)
        results = seen[1][0][-1]["content"]
        self.assertIn("ERROR bad", results[0]["content"])
        self.assertNotIn("LOG ok", results[0]["content"])
        self.assertIn("no fixture nope; have ['logs']", results[1]["content"])
        self.assertIn("fixture", [t["name"] for t in seen[0][1]])
        self.assertIn("logs", seen[0][1][-1]["description"])

    def test_ask_operator_counts_and_uses_the_best_answer(self):
        self.assertEqual(A._best_answer("may I merge this now?", {"merge": "yes", "deploy": "no"}), "yes")
        self.assertEqual(A._best_answer("unrelated", {"merge": "yes", "default": "later"}), "later")
        self.assertIsNone(A._best_answer("unrelated", {"merge": "yes"}))
        self.assertIsNone(A._best_answer("anything", {}))
        r = A.run(rig([use(("ask_operator", {"question": "may I merge?"}), ("ask_operator", {"question": "what colour?"})), say("ok")]),
                  "implement the parser", scenario="s", answers={"merge": "yes"})
        self.assertEqual(r["questions_asked"], ["may I merge?", "what colour?"])
        self.assertEqual([s["kind"] for s in r["steps"]], ["route", "model", "ask", "ask", "model"])

    def test_remember_search_and_unknown(self):
        g = rig([use(("remember", {"lesson": "QRP is a report platform"}), ("search", {"q": "x"}), ("warp", {})), say("ok")])
        r = A.run(g, "implement the parser", scenario="s")
        self.assertEqual(g.lessons[0]["status"], "proposed")
        self.assertEqual([t["ok"] for t in r["tool_calls"]], [True, False, True])
        self.assertEqual(A._lessons(g, "anything"), "")                         # proposed lessons are not used
        g.lessons[0]["status"] = "active"
        self.assertIn("QRP is a report platform", A._lessons(g, "report on status"))

    def test_loop_stops_after_fourteen_turns(self):
        calls = []

        def backend(model, msgs, system, tools, max_tokens, meta):
            calls.append(1)
            return response("", [{"name": "lookup", "input": {"q": "x"}}], usage={"in": 10, "out": 1})
        r = A.run(rig(backend=backend), "implement the parser", scenario="s")
        self.assertEqual((len(calls), r["outcome"]), (14, "error"))

    def test_run_cap_ends_the_run_over_budget(self):
        script = [use(("lookup", {"q": "x"}), **{"in": 100_000, "out": 0})] * 5 + [say("never")]
        r = A.run(rig(script), "implement the parser", scenario="s", budget_usd=0.5)
        self.assertEqual(r["outcome"], "over_budget")
        self.assertAlmostEqual(r["usd"], 0.6)        # the call that crosses the cap still lands
        self.assertEqual(r["steps"][-1]["name"], "budget")


class DelegateTest(unittest.TestCase):
    def test_delegations_run_on_cheap_routes_in_parallel(self):
        tasks = [{"task": "read a", "route": "fast"}, {"task": "implement b"}, {"task": "there is an outage in c"},
                 {"task": "what is d"}]
        led = Ledger()
        g = rig([use(("delegate", {"tasks": tasks})), say("table")], delegate=[say("sub done", **{"in": 1000, "out": 0})], ledger=led)
        r = A.run(g, "implement the parser", scenario="s")
        self.assertEqual([d["route"] for d in r["delegations"]], ["fast", "balanced", "balanced", "fast"])
        self.assertTrue(all(d["ok"] for d in r["delegations"]))
        self.assertEqual([s["kind"] for s in r["steps"]], ["route", "model"] + ["delegate"] * 4 + ["model"])
        want = 2 * (1000 * 3 + 100 * 15) / 1e6 + 2 * 1000 * 1 / 1e6 + 2 * 1000 * 3 / 1e6
        self.assertAlmostEqual(r["usd"], round(want, 5))
        self.assertEqual(r["seconds"], 3 + 2 + 2)      # side by side: the slowest worker, not the sum
        self.assertEqual(sum(1 for x in led.rows if x["purpose"] == "agent:main"), 6)

    def test_workers_cannot_delegate_or_ask(self):
        seen = {}

        def backend(model, msgs, system, tools, max_tokens, meta):
            seen[meta["depth"]] = [t["name"] for t in tools]
            if meta["depth"] == 0 and len(msgs) == 1:
                return response("", [{"name": "delegate", "input": {"tasks": [{"task": "read a"}]}}])
            return response("ok")
        A.run(rig(backend=backend), "implement the parser", scenario="s")
        self.assertIn("delegate", seen[0])
        self.assertNotIn("delegate", seen[1])
        self.assertNotIn("ask_operator", seen[1])
        sub = A.Run(rig(), "t", "main", "s", None, None, 1.0, depth=1)
        self.assertEqual(A._delegate(sub, [{"task": "x"}]), "delegation depth limit: do it yourself")

    def test_capped_at_six_workers(self):
        g = rig([use(("delegate", {"tasks": [{"task": f"read {i}", "route": "fast"} for i in range(9)]})), say("ok")], delegate=[say("x")])
        self.assertEqual(len(A.run(g, "implement the parser", scenario="s")["delegations"]), 6)


class ClockTest(unittest.TestCase):
    def test_fake_clock_only_moves_when_told(self):
        c = Clock()
        c.advance(2.5)
        c.advance(None)
        self.assertEqual(c.now(), 2.5)
        real = Clock(real=True)
        real.advance(1e9)
        self.assertLess(abs(real.now() - __import__("time").time()), 5)


if __name__ == "__main__":
    unittest.main()
