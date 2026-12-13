"""main.py through the SDK, with a scripted core answering its api calls. The real core and
daemon are exercised in tests/e2e."""
import os
import tempfile
import time
import tomllib
import unittest

import helpers as h
import rita_sdk as rita

import main


class Core:
    def __init__(self, state, config):
        self.state, self.config, self.rows, self.fail = state, config, [], False

    def record(self, model, usd, **over):
        row = {"id": len(self.rows) + 1, "ts_ms": int(time.time() * 1000), "session": "s1", "plugin": "scout", "model": model,
               "purpose": "router", "input_tokens": 1000, "output_tokens": 10, "usd": usd, "list_price": False}
        row.update(over)
        self.rows.append(row)

    def __call__(self, verb, args):
        if verb == "config.get":
            return (self.config or {}).get(args["key"]) if "key" in args else self.config
        if verb == "paths.get":
            return self.state
        if verb == "meter.rows" and not self.fail:
            return [r for r in self.rows if r["ts_ms"] >= args.get("since_ms", 0)]
        raise rita.ApiError("store", "the core's meter is not readable")


class Main(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.core = Core(self.tmp.name, {"budget_usd_per_day": 10.0})
        rita.api._transport = self.core
        self.addCleanup(setattr, rita.api, "_transport", None)

    def invoke(self, action, args=None):
        out = rita._invoke(action, args or {})
        return out.get("result", out)

    def test_a_core_model_call_shows_in_usage_and_the_budget(self):
        self.core.record("fast", 1.5)
        self.core.record("deep", 20.0, list_price=True, plugin="review")
        usage = self.invoke("usage", {"group_by": ["plugin", "model"]})
        self.assertEqual(usage["core_sync"], {"pulled": 2, "ingested": 2, "repriced": 0})
        self.assertEqual([(g["plugin"], g["model"], g["usd"], g["equivalent_usd"]) for g in usage["groups"]],
                         [("review", "deep", 0.0, 20.0), ("scout", "fast", 1.5, 0.0)])
        budget = self.invoke("budget")
        self.assertEqual((budget["over_budget"], budget["spent_usd"], budget["budget_usd_per_day"]), (False, 1.5, 10.0))
        self.assertEqual(len(self.invoke("rows", {"limit": 1})["rows"]), 1)
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "meter.sqlite")))

    def test_direct_ingest_joins_the_same_ledger(self):
        self.core.record("fast", 1.5)
        out = self.invoke("ingest", {"record": h.call(), "plugin": "delegate"})
        self.assertEqual((out["usd"], out["known_model"]), (4.5, True))
        out = self.invoke("ingest", {"records": [h.call(call_id="c1"), h.call(call_id="c1"), 7]})
        self.assertEqual((out["ingested"], out["results"][2]["error"]["code"]), (1, "bad_record"))
        self.assertEqual(self.invoke("usage")["totals"]["usd"], 10.5)
        self.assertEqual(self.invoke("budget")["reason"], "over_budget")

    def test_unknown_model_is_null_and_blocks_the_budget(self):
        self.core.record("mystery", None)
        self.assertEqual(self.invoke("budget")["reason"], "unpriced_calls")
        self.core.rows[0]["usd"] = 0.5  # the core priced it after its table gained the row
        self.assertEqual((self.invoke("budget")["reason"], self.invoke("budget")["spent_usd"]), ("ok", 0.5))
        out = self.invoke("ingest", {"record": h.call(model_key="mystery")})
        self.assertEqual((out["usd"], out["flags"]), (None, ["unknown_model"]))
        self.assertEqual(self.invoke("budget")["reason"], "unpriced_calls")
        overlay = os.path.join(self.tmp.name, "prices.toml")
        with open(overlay, "w") as f:
            f.write('as_of = "2027-01-01"\n[models.mystery]\ninput_per_mtok = 1.0\noutput_per_mtok = 1.0\n')
        self.core.config["prices_overlay"] = overlay
        self.assertEqual(self.invoke("reprice")["repriced"], 1)
        self.assertEqual(self.invoke("budget")["reason"], "ok")

    def test_budget_fails_closed(self):
        self.assertEqual(self.invoke("budget")["reason"], "ok")  # synced with the core, nothing spent
        self.core.config["required_sources"] = ["adapter"]
        self.assertEqual(self.invoke("budget")["reason"], "spend_missing")
        self.invoke("heartbeat", {"source": "adapter"})
        self.assertEqual(self.invoke("budget")["reason"], "ok")
        self.core.config["max_spend_age_s"] = 0.2
        time.sleep(0.3)
        self.assertEqual(self.invoke("budget")["reason"], "spend_stale")  # the adapter went quiet
        self.core.config = {"budget_usd_per_day": 10.0}
        self.core.fail = True
        out = self.invoke("budget")
        self.assertEqual((out["over_budget"], out["reason"]), (True, "ledger_unreadable"))
        self.assertIn("error", self.invoke("usage")["core_sync"])
        self.core.fail = False
        self.core.config = {}
        self.assertEqual(self.invoke("budget")["reason"], "budget_missing")
        self.core.config = {"budget_usd_per_day": 10.0, "db_path": os.path.join(self.tmp.name, "no", "dir", "m.sqlite")}
        self.assertEqual(self.invoke("budget")["reason"], "ledger_unreadable")
        self.core.config = {"budget_usd_per_day": 10.0, "prices_overlay": "/nonexistent.toml"}
        self.assertEqual(self.invoke("budget")["reason"], "ledger_unreadable")

    def test_an_argument_can_lower_the_cap_but_not_raise_it(self):
        self.core.record("fast", 4.5)
        self.assertTrue(self.invoke("budget", {"budget_usd_per_day": 4.0})["over_budget"])
        self.assertEqual(self.invoke("budget", {"budget_usd_per_day": 1000.0})["budget_usd_per_day"], 10.0)

    def test_prices_and_errors(self):
        prices = self.invoke("prices")
        self.assertRegex(prices["as_of"], r"^\d{4}-\d\d-\d\d$")
        self.assertIn("age_days", prices)
        self.assertEqual(self.invoke("usage", {"group_by": ["vendor"]})["error"]["code"], "bad_args")
        self.assertEqual(self.invoke("ingest", {"record": "x"})["error"]["code"], "bad_record")
        self.assertEqual(self.invoke("nope")["error"]["code"], "unknown_action")

    def test_manifest_matches_main(self):
        with open(os.path.join(h.ROOT, "plugin.toml"), "rb") as f:
            m = tomllib.load(f)
        self.assertEqual(m["plugin"]["name"], "meter")
        self.assertEqual(set(m["actions"]), set(rita._actions))
        self.assertTrue(m["capabilities"]["meter"])


if __name__ == "__main__":
    unittest.main()
