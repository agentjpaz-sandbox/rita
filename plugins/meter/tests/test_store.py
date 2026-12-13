"""One suite, run against every store: the fake and SQLite must behave the same."""
import os
import sqlite3
import tempfile
import unittest

import helpers as h
from meter.store import COLUMNS, MemoryStore, SqliteStore


def row(ts, usd=0.5, call_id=None, **over):
    r = dict.fromkeys(COLUMNS)
    r.update(ts=ts, ingested_at=ts, usd=usd, call_id=call_id, estimate=False, flags=[], billing="api", plugin="p")
    r.update(over)
    return r


class Suite:
    def make(self):
        raise NotImplementedError

    def test_add_and_read_back_every_column(self):
        s = self.make()
        rid, inserted = s.add(row(10.0, flags=["unknown_model"], estimate=True, tokens_out=7, usd=None))
        self.assertTrue(inserted)
        got = s.rows()[0]
        self.assertEqual(set(got), {"id", *COLUMNS})
        self.assertEqual((got["id"], got["flags"], got["estimate"], got["tokens_out"], got["usd"]), (rid, ["unknown_model"], True, 7, None))

    def test_call_id_is_idempotent(self):
        s = self.make()
        first, _ = s.add(row(1.0, call_id="c1"))
        again, inserted = s.add(row(2.0, call_id="c1", usd=99.0))
        self.assertEqual((again, inserted), (first, False))
        self.assertEqual(s.spend()["usd"], 0.5)
        s.add(row(3.0))
        s.add(row(4.0))  # rows without a call_id never collide
        self.assertEqual(s.spend()["calls"], 3)

    def test_window_is_half_open_and_ordered(self):
        s = self.make()
        for ts in (30.0, 10.0, 20.0):
            s.add(row(ts))
        self.assertEqual([r["ts"] for r in s.rows(since=10.0, until=30.0)], [10.0, 20.0])
        self.assertEqual([r["ts"] for r in s.rows(newest_first=True, limit=2)], [30.0, 20.0])

    def test_spend_counts_null_usd_as_unpriced_not_zero(self):
        s = self.make()
        s.add(row(1.0, usd=0.25))
        s.add(row(2.0, usd=None))
        s.add(row(99.0, usd=5.0))
        self.assertEqual(s.spend(0.0, 50.0), {"usd": 0.25, "calls": 2, "unpriced": 1})
        self.assertEqual(self.make().spend(), {"usd": 0.0, "calls": 0, "unpriced": 0})

    def test_update_and_meta(self):
        s = self.make()
        rid, _ = s.add(row(1.0, usd=None, flags=["unknown_model"]))
        s.update(rid, {"usd": 1.5, "flags": ["repriced"], "estimate": True, "not_a_column": 1})
        got = s.rows()[0]
        self.assertEqual((got["usd"], got["flags"], got["estimate"]), (1.5, ["repriced"], True))
        self.assertIsNone(s.get_meta("k"))
        s.set_meta("k", "1")
        s.set_meta("k", "2")
        self.assertEqual(s.get_meta("k"), "2")


class Memory(Suite, unittest.TestCase):
    def make(self):
        return MemoryStore()


class Sqlite(Suite, unittest.TestCase):
    def make(self):
        store = SqliteStore(":memory:")
        self.addCleanup(store.close)
        return store

    def test_persists_and_shares_a_database(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "core.sqlite")
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE meter (id INTEGER PRIMARY KEY)")  # someone else's table
            conn.commit()
            SqliteStore(conn, table="ledger_v1").add(row(1.0))
            conn.close()
            again = SqliteStore(path, table="ledger_v1")
            self.assertEqual(again.spend()["calls"], 1)
            again.close()
        with self.assertRaises(ValueError):
            SqliteStore(":memory:", table="x; DROP TABLE y")


if __name__ == "__main__":
    unittest.main()
