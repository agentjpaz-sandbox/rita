import tomllib
import unittest
from unittest import mock

import helpers as h
from meter import ledger
from meter.ledger import BadRecord
from meter.store import COLUMNS, MemoryStore

NOW, DAY = h.NOW, h.DAY


class Ingest(unittest.TestCase):
    def test_api_call_is_priced_into_usd(self):
        m = h.meter()
        out = m.ingest(h.call(tokens_cache_read=1_000_000, tokens_cache_write=1_000_000, model_id="vendor-b-1"))
        row = m.store.rows()[0]
        self.assertEqual(set(row), {"id", *COLUMNS})
        self.assertAlmostEqual(row["usd"], 3.0 + 1.5 + 0.3 + 3.75)
        self.assertEqual(out["usd"], row["usd"])
        self.assertIsNone(row["equivalent_usd"])
        self.assertEqual((row["billing"], row["price_source"], row["estimate"], row["flags"]), ("api", "assumed", True, []))
        self.assertEqual((row["model_key"], row["model_id"]), ("balanced", "vendor-b-1"))  # both kept
        self.assertEqual(row["price_table_version"], m.prices.table_version)
        self.assertEqual((row["ts"], row["ingested_at"], row["tokens_reasoning"]), (NOW, NOW, 0))

    def test_plan_call_has_zero_usd_and_a_separate_equivalent(self):
        m = h.meter()
        m.ingest(h.call(billing="plan"))
        row = m.store.rows()[0]
        self.assertEqual((row["usd"], row["equivalent_usd"], row["estimate"]), (0.0, 4.5, True))

    def test_self_hosted_call(self):
        m = h.meter()
        m.ingest(h.call(billing="self_hosted", model_key="local"))
        row = m.store.rows()[0]
        self.assertEqual((row["usd"], row["equivalent_usd"], row["price_source"]), (0.0, 0.0, "zero-cost"))

    def test_unknown_model_is_recorded_with_null_cost_and_flagged(self):
        m = h.meter()
        out = m.ingest(h.call(model_key="brand-new", model_id="vendor-brand-new-1"))
        row = m.store.rows()[0]
        self.assertIsNone(row["usd"])
        self.assertIsNot(row["usd"], 0.0)
        self.assertEqual((row["price_source"], row["flags"]), ("unknown", ["unknown_model"]))
        self.assertEqual((out["known_model"], out["usd"]), (False, None))
        self.assertEqual(row["tokens_in_uncached"], 1_000_000)  # the usage is kept for repricing

    def test_unknown_model_on_a_plan_keeps_usd_zero_but_a_null_equivalent(self):
        m = h.meter()
        m.ingest(h.call(model_key="brand-new", billing="plan"))
        row = m.store.rows()[0]
        self.assertEqual((row["usd"], row["equivalent_usd"]), (0.0, None))
        self.assertIn("unknown_model", row["flags"])

    def test_red_pricing_an_unknown_model_at_zero_would_hide_it(self):
        # Seeded red: swap in a table that answers 0.0 for unknown models (the bug this plugin
        # must never have) and watch the budget check pass a day it should refuse.
        from meter.pricing import Priced

        m = h.meter()
        m.ingest(h.call(model_key="brand-new"))
        self.assertEqual(m.budget(100.0)["reason"], "unpriced_calls")
        zero = lambda *a, **k: Priced(cost=0.0, known=True, source="table", model_key=None)  # noqa: E731
        with mock.patch.object(type(m.prices), "price", zero):
            broken = h.meter()
            broken.ingest(h.call(model_key="brand-new"))
            self.assertFalse(broken.budget(100.0)["over_budget"])

    def test_missing_or_garbage_usage_is_null_and_flagged(self):
        for bad in ({"tokens_out": None}, {"tokens_in_uncached": -5}, {"tokens_out": 1.5}, {"tokens_cache_read": "many"},
                    {"tokens_out": True}, {"tokens_out": float("nan")}):
            m = h.meter()
            m.ingest(h.call(**bad))
            row = m.store.rows()[0]
            self.assertIsNone(row["usd"], bad)
            self.assertIn("usage_missing", row["flags"], bad)

    def test_billing_defaults_to_the_one_that_counts(self):
        m = h.meter()
        m.ingest(h.call(billing=None))
        m.ingest(h.call(billing="free-lunch"))
        for row in m.store.rows():
            self.assertEqual((row["billing"], row["usd"], row["flags"]), ("api", 4.5, ["billing_assumed"]))

    def test_future_timestamp_is_clamped_so_it_counts_today(self):
        m = h.meter()
        m.ingest(h.call(ts=NOW + 10 * 86400))
        row = m.store.rows()[0]
        self.assertEqual((row["ts"], row["flags"]), (NOW, ["ts_clamped"]))
        m.ingest(h.call(ts=NOW - 86400))
        self.assertEqual(m.store.rows()[0]["ts"], NOW - 86400)

    def test_caller_identity_from_the_core_wins(self):
        m = h.meter()
        m.ingest(h.call(plugin="liar"), plugin="scout")
        self.assertEqual(m.store.rows()[0]["plugin"], "scout")

    def test_call_id_makes_ingestion_idempotent(self):
        m = h.meter()
        first = m.ingest(h.call(call_id="msg-1"))
        again = m.ingest(h.call(call_id="msg-1"))
        self.assertEqual((again["id"], again["duplicate"]), (first["id"], True))
        self.assertEqual(m.store.spend()["usd"], 4.5)

    def test_only_a_non_object_is_refused(self):
        m = h.meter()
        with self.assertRaises(BadRecord):
            m.ingest("tokens: lots")
        out = m.ingest_many([h.call(), None, {}])
        self.assertEqual([("error" in r) for r in out], [False, True, False])
        self.assertEqual(m.store.rows()[-1]["flags"], ["billing_assumed", "usage_missing", "unknown_model"])

    def test_reprice_fills_only_unknown_rows(self):
        from meter.pricing import PriceTable

        m = h.meter()
        m.ingest(h.call(model_key="brand-new"))
        m.ingest(h.call())
        self.assertEqual(m.reprice(), {"repriced": 0, "still_unknown": 1, "since_day": DAY, "until_day": DAY})
        over = {"as_of": "2027-01-10", "version": "ops", "models": {"brand-new": {"input_per_mtok": 10.0, "output_per_mtok": 10.0}}}
        with open(h.PRICES, "rb") as f:
            m.prices = PriceTable(tomllib.load(f), over)
        self.assertEqual(m.reprice()["repriced"], 1)
        rows = m.store.rows()
        self.assertEqual((rows[0]["usd"], rows[0]["flags"], rows[0]["price_source"]), (11.0, ["repriced"], "table"))
        self.assertEqual(rows[1]["usd"], 4.5)
        self.assertNotIn("repriced", rows[1]["flags"])
        self.assertFalse(m.budget(100.0)["over_budget"])


class Usage(unittest.TestCase):
    def setUp(self):
        self.m = h.meter()
        self.m.ingest(h.call(plugin="scout", purpose="router", model_key="fast"))                    # 1.5
        self.m.ingest(h.call(plugin="scout", purpose="judge", model_key="balanced"))                 # 4.5
        self.m.ingest(h.call(plugin="review", purpose="review", model_key="deep", billing="plan"))   # eq 22.5
        self.m.ingest(h.call(plugin="review", purpose="review", model_key="mystery"))                # null
        self.m.ingest(h.call(plugin="scout", purpose="router", model_key="fast", ts=NOW - 86400))    # yesterday

    def test_by_plugin(self):
        u = self.m.usage(("plugin",))
        by = {g["plugin"]: g for g in u["groups"]}
        self.assertEqual((by["scout"]["calls"], by["scout"]["usd"], by["scout"]["usd_complete"]), (3, 7.5, True))
        self.assertEqual((by["review"]["usd"], by["review"]["equivalent_usd"]), (0.0, 22.5))
        self.assertEqual((by["review"]["unpriced_calls"], by["review"]["usd_complete"]), (1, False))
        self.assertEqual(by["review"]["unknown_model_calls"], 1)
        self.assertEqual(by["scout"]["tokens_in_uncached"], 3_000_000)

    def test_usd_and_equivalent_are_never_added(self):
        t = self.m.usage(("day",))["totals"]
        self.assertEqual((t["usd"], t["equivalent_usd"], t["calls"]), (7.5, 22.5, 5))
        self.assertFalse(t["usd_complete"])

    def test_by_model_purpose_day(self):
        u = self.m.usage(("day", "model", "purpose"))
        keys = [(g["day"], g["model"], g["purpose"]) for g in u["groups"]]
        self.assertEqual(keys, sorted(keys))
        self.assertIn(("2027-01-14", "fast", "router"), keys)
        self.assertIn((DAY, "mystery", "review"), keys)
        self.assertEqual(u["price_table"]["as_of"], self.m.prices.as_of.isoformat())

    def test_day_range(self):
        self.assertEqual(self.m.usage(("day",), since_day=DAY, until_day=DAY)["totals"]["calls"], 4)
        self.assertEqual(self.m.usage(("day",), until_day="2027-01-14")["totals"]["calls"], 1)
        self.assertEqual((self.m.usage()["since_day"], self.m.usage()["until_day"]), ("2027-01-09", DAY))

    def test_bad_arguments(self):
        for bad in (("vendor",), ("day", "day")):
            with self.assertRaises(ValueError):
                self.m.usage(bad)
        with self.assertRaises(ValueError):
            self.m.usage(("day",), since_day="2027-02-01", until_day=DAY)
        with self.assertRaises(ValueError):
            self.m.usage(("day",), since_day="yesterday")


class Budget(unittest.TestCase):
    def test_under_budget_needs_fresh_priced_spend(self):
        m = h.meter()
        m.ingest(h.call())
        b = m.budget(10.0)
        self.assertEqual((b["over_budget"], b["reason"], b["spent_usd"], b["remaining_usd"], b["day"]), (False, "ok", 4.5, 5.5, DAY))

    def test_reaching_the_cap_is_over(self):
        m = h.meter()
        m.ingest(h.call())
        self.assertEqual(m.budget(4.5)["reason"], "over_budget")
        self.assertEqual(m.budget(4.51)["reason"], "ok")

    def test_plan_equivalents_never_trip_an_api_budget(self):
        m = h.meter()
        m.ingest(h.call(billing="plan", model_key="deep", tokens_out=50_000_000))
        b = m.budget(1.0)
        self.assertEqual((b["over_budget"], b["spent_usd"]), (False, 0.0))

    def test_yesterdays_spend_does_not_count_today(self):
        m = h.meter()
        m.ingest(h.call(ts=NOW - 86400))
        self.assertEqual(m.budget(1.0)["spent_usd"], 0.0)

    def test_missing_spend_data_is_over_budget(self):
        b = h.meter().budget(10.0)  # an empty ledger nobody has ever synced: unknown, not zero
        self.assertEqual((b["over_budget"], b["reason"]), (True, "spend_missing"))
        self.assertIn("heartbeat", b["fix"])

    def test_stale_spend_data_is_over_budget(self):
        clock = h.Clock()
        m = h.meter(clock=clock)
        m.ingest(h.call())
        clock.advance(ledger.DEFAULT_MAX_SPEND_AGE_S)
        self.assertFalse(m.budget(10.0)["over_budget"])
        clock.advance(1)
        b = m.budget(10.0)
        self.assertEqual((b["over_budget"], b["reason"], b["spent_usd"]), (True, "spend_stale", 4.5))
        m.heartbeat("scout")  # the feeder says: nothing new, and I am alive
        self.assertFalse(m.budget(10.0)["over_budget"])
        for nonsense in (0, -5, "soon", None):  # a nonsense limit falls back to the default, not to "no limit"
            self.assertEqual(m.budget(10.0, max_age_s=nonsense)["reason"], "ok")
        clock.advance(30)
        self.assertEqual(m.budget(10.0, max_age_s=10)["reason"], "spend_stale")

    def test_red_ignoring_staleness_would_report_under_budget(self):
        # Seeded red: with the freshness check disabled, a ledger nobody has written to for a
        # day reports "under budget" on spend it cannot know.
        clock = h.Clock()
        m = h.meter(clock=clock)
        m.heartbeat()
        clock.advance(86400)
        self.assertTrue(m.budget(10.0)["over_budget"])
        with mock.patch.object(ledger, "DEFAULT_MAX_SPEND_AGE_S", float("inf")):
            self.assertFalse(m.budget(10.0, max_age_s=None)["over_budget"])

    def test_every_required_source_must_be_fresh(self):
        clock = h.Clock()
        m = h.meter(clock=clock)
        m.heartbeat("scout")
        self.assertEqual(m.budget(10.0, required_sources=["scout", "review"])["reason"], "spend_missing")
        clock.advance(1000)
        m.heartbeat("review")
        b = m.budget(10.0, required_sources=["scout", "review"])
        self.assertEqual(b["reason"], "spend_stale")  # one live feeder does not vouch for a dead one
        self.assertFalse(m.budget(10.0)["over_budget"])
        m.heartbeat("scout")
        self.assertFalse(m.budget(10.0, required_sources=["scout", "review"])["over_budget"])

    def test_future_dated_sync_is_over_budget(self):
        m = h.meter()
        m.heartbeat("scout", now=NOW + 3600)
        self.assertEqual(m.budget(10.0)["reason"], "spend_future")

    def test_unpriced_calls_today_are_over_budget(self):
        m = h.meter()
        m.ingest(h.call(model_key="mystery"))
        b = m.budget(1000.0)
        self.assertEqual((b["over_budget"], b["reason"], b["unpriced_calls"]), (True, "unpriced_calls", 1))

    def test_no_cap_is_not_unlimited(self):
        m = h.meter()
        m.heartbeat()
        for cap in (None, 0, -1, "10", True, float("nan"), float("inf")):
            b = m.budget(cap)
            self.assertEqual((b["over_budget"], b["reason"]), (True, "budget_missing"), cap)

    def test_unreadable_ledger_is_over_budget(self):
        class Broken(MemoryStore):
            def spend(self, since=None, until=None):
                raise OSError("database is locked")

        class Lying(MemoryStore):
            def spend(self, since=None, until=None):
                return {"usd": float("nan"), "calls": 1, "unpriced": 0}

        class NoMeta(MemoryStore):
            def get_meta(self, key):
                raise OSError("gone")

        for store in (Broken(), Lying(), NoMeta()):
            m = h.meter(store=store)
            try:
                m.heartbeat()
            except OSError:
                pass
            b = m.budget(10.0)
            self.assertEqual((b["over_budget"], b["reason"]), (True, "ledger_unreadable"), type(store).__name__)

    def test_corrupt_sync_marker_reads_as_missing(self):
        m = h.meter()
        m.store.set_meta(ledger.SYNC_KEY, "{not json")
        self.assertEqual(m.budget(10.0)["reason"], "spend_missing")
        m.store.set_meta(ledger.SYNC_KEY, '{"scout": "noon"}')
        self.assertEqual(m.budget(10.0)["reason"], "spend_missing")


def core_row(id, model="fast", usd=1.0, ts_ms=None, **over):
    row = {"id": id, "ts_ms": int(NOW * 1000) if ts_ms is None else ts_ms, "session": "s1", "plugin": "scout", "model": model,
           "purpose": "router", "input_tokens": 1_000_000, "output_tokens": 0, "usd": usd, "list_price": False}
    row.update(over)
    return row


class CoreSync(unittest.TestCase):
    def test_core_rows_land_once_with_the_cores_price(self):
        m = h.meter()
        self.assertEqual(m.core_since_ms(), 0)
        out = m.sync_core([core_row(1, usd=1.25), core_row(2, model="deep", usd=9.0, list_price=True)])
        self.assertEqual(out, {"pulled": 2, "ingested": 2, "repriced": 0})
        self.assertEqual(m.sync_core([core_row(1, usd=1.25)])["ingested"], 0)  # idempotent
        api, plan = m.store.rows()
        self.assertEqual((api["call_id"], api["usd"], api["price_source"], api["price_table_version"], api["plugin"]),
                         ("core:1", 1.25, "core", "core", "scout"))  # the core's figure, not this table's 1.0
        self.assertEqual((plan["billing"], plan["usd"], plan["equivalent_usd"]), ("plan", 0.0, 9.0))
        self.assertEqual(m.core_since_ms(), int(NOW * 1000))
        self.assertFalse(m.budget(10.0, required_sources=["core"])["over_budget"])  # a sync is a heartbeat for core

    def test_a_core_row_with_no_price_blocks_until_the_core_prices_it(self):
        m = h.meter()
        early = int((NOW - 3600) * 1000)
        m.sync_core([core_row(1, model="mystery", usd=None, ts_ms=early), core_row(2)])
        row = m.store.rows()[0]
        self.assertEqual((row["usd"], row["flags"], row["price_source"]), (None, ["unknown_model"], "unknown"))
        self.assertEqual(m.budget(100.0)["reason"], "unpriced_calls")
        self.assertEqual(m.reprice()["repriced"], 0)  # this table does not price the core's rows
        self.assertEqual(m.core_since_ms(), early)  # so the next pull re-reads the unpriced row
        out = m.sync_core([core_row(1, model="mystery", usd=2.0, ts_ms=early), core_row(2)])
        self.assertEqual(out, {"pulled": 2, "ingested": 0, "repriced": 1})
        row = m.store.rows()[0]
        self.assertEqual((row["usd"], row["flags"], row["price_source"]), (2.0, ["repriced"], "core"))
        self.assertEqual(m.budget(100.0)["spent_usd"], 3.0)
        self.assertEqual(m.core_since_ms(), int(NOW * 1000))

    def test_malformed_core_rows_are_refused_not_skipped(self):
        m = h.meter()
        for bad in ("rows", [{"ts_ms": 1}], [7]):
            with self.assertRaises(BadRecord):
                m.sync_core(bad)
        self.assertEqual(m.budget(10.0, required_sources=["core"])["reason"], "spend_missing")


if __name__ == "__main__":
    unittest.main()
