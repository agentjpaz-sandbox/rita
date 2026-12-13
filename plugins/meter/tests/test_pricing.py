import os
import tempfile
import unittest
from datetime import date

import helpers as h
from meter.pricing import PriceError, PriceTable

BASE = {"version": "t", "as_of": "2026-12-01", "models": {"m": {"input_per_mtok": 2.0, "output_per_mtok": 10.0}}}


class Table(unittest.TestCase):
    def test_bundled_table_loads_with_an_explicit_as_of(self):
        t = PriceTable.load(h.PRICES)
        self.assertIsInstance(t.as_of, date)
        self.assertEqual(t.table_version, f"1@{t.as_of.isoformat()}")
        self.assertEqual(set(t.rows), {"local", "fast", "balanced", "deep"})

    def test_as_of_is_required(self):
        for bad in ({}, {"as_of": ""}, {"as_of": "last week"}, {"as_of": 20261201}):
            with self.assertRaises(PriceError) as e:
                PriceTable({**BASE, **bad} if bad else {k: v for k, v in BASE.items() if k != "as_of"})
            self.assertIn("as_of", str(e.exception))

    def test_bad_rows_are_refused(self):
        for row in ({"input_per_mtok": 1.0}, {"input_per_mtok": -1, "output_per_mtok": 1}, {"input_per_mtok": "1", "output_per_mtok": 1},
                    {"input_per_mtok": float("nan"), "output_per_mtok": 1}, {"input_per_mtok": 1, "output_per_mtok": 1, "source": "guess"},
                    {"input_per_mtok": True, "output_per_mtok": 1}):
            with self.assertRaises(PriceError):
                PriceTable(dict(BASE, models={"m": row}))
        with self.assertRaises(PriceError):
            PriceTable(dict(BASE, models={}))
        with self.assertRaises(PriceError):
            PriceTable(dict(BASE, model_ids={"x-": "absent"}))
        with self.assertRaises(PriceError):
            PriceTable.load("/nonexistent/prices.toml")

    def test_price_arithmetic_with_cache_rates(self):
        t = PriceTable.load(h.PRICES)
        p = t.price("balanced", None, {"tokens_in_uncached": 1_000_000, "tokens_cache_read": 1_000_000,
                                       "tokens_cache_write": 1_000_000, "tokens_out": 1_000_000})
        self.assertEqual((p.cost, p.known, p.source, p.flags), (3.0 + 0.3 + 3.75 + 15.0, True, "assumed", ()))
        self.assertEqual(t.price("local", None, {"tokens_in_uncached": 5, "tokens_out": 5}).cost, 0.0)

    def test_unknown_model_is_null_never_zero(self):
        t = PriceTable.load(h.PRICES)
        for key, mid in (("mystery", None), (None, "vendor-new-9"), (None, None), ("", "")):
            p = t.price(key, mid, {"tokens_in_uncached": 10, "tokens_out": 10})
            self.assertIsNone(p.cost)
            self.assertIsNot(p.cost, 0.0)
            self.assertEqual((p.known, p.source, p.flags), (False, "unknown", ("unknown_model",)))

    def test_missing_cache_rate_charges_full_input_and_says_so(self):
        t = PriceTable(BASE)
        p = t.price("m", None, {"tokens_in_uncached": 0, "tokens_cache_read": 1_000_000, "tokens_out": 0})
        self.assertEqual((p.cost, p.flags), (2.0, ("cache_price_assumed",)))
        self.assertEqual(t.price("m", None, {"tokens_in_uncached": 1, "tokens_out": 1}).flags, ())

    def test_model_id_prefix_resolves_to_a_key(self):
        t = PriceTable(dict(BASE, model_ids={"vendor-m": "m", "vendor-m-big": "m"}))
        self.assertEqual(t.resolve(None, "vendor-m-big-2027"), "m")
        self.assertEqual(t.resolve("m", "anything"), "m")
        self.assertIsNone(t.resolve("nope", "other-x"))

    def test_overlay_replaces_rows_and_keeps_the_older_date(self):
        over = {"version": "ops", "as_of": "2026-06-01", "models": {"m": {"input_per_mtok": 4.0, "output_per_mtok": 20.0, "source": "table"}}}
        t = PriceTable(BASE, over)
        self.assertEqual(t.rows["m"].input, 4.0)
        self.assertEqual(t.table_version, "t+ops@2026-06-01")
        with self.assertRaises(PriceError):
            PriceTable(BASE, {"models": {}})  # an overlay needs its own as_of
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "o.toml")
            with open(path, "w") as f:
                f.write('as_of = 2027-01-02\n[models.fast]\ninput_per_mtok = 9.0\noutput_per_mtok = 9.0\n')
            self.assertEqual(PriceTable.load(h.PRICES, path).rows["fast"].input, 9.0)

    def test_describe(self):
        d = PriceTable(BASE).describe(today=date(2026, 12, 11))
        self.assertEqual((d["as_of"], d["age_days"]), ("2026-12-01", 10))
        self.assertIn("never priced at zero", d["unknown_model"])


if __name__ == "__main__":
    unittest.main()
