"""The registry tests the design asks for: expiry, corrupt record, two-writer merge and clamp
with an injected clock (T1); recovery by clock, by poller and by operator (T4); the detector on
a limit failure and on a similar non-limit failure (T5)."""
import unittest
from datetime import datetime, timezone

import helpers as h
from headroom import availability as av

NOW = h.NOW


def registry():
    clock = h.Clock()
    warnings = []
    return av.Registry(av.MemoryStore(), clock=clock, warn=warnings.append), clock, warnings


class Reading(unittest.TestCase):
    def test_no_record_is_up_and_nothing_writes_up(self):
        r, _, _ = registry()
        self.assertEqual(r.status("e1").state, "up")
        with self.assertRaises(ValueError):
            r.set("e1", "up", "outage", "op")
        self.assertEqual(r.store.data, {})

    def test_limited_expires_by_itself(self):
        r, clock, _ = registry()
        r.set("e1", "limited", "usage_limit", "probe", until=NOW + 600)
        self.assertEqual(r.status("e1").state, "limited")
        clock.advance(599)
        self.assertEqual(r.status("e1").state, "limited")
        clock.advance(1)
        self.assertEqual(r.status("e1").state, "up")

    def test_corrupt_record_reads_as_not_latched_with_one_warning(self):
        for bad in ("garbage", {"schema": 1}, {"schema": 2, "engine": "e1"}, [1, 2],
                    {"schema": 1, "engine": "e1", "state": "limited", "until": "soon", "retry_after": 1,
                     "observed_at": 1, "cause": "outage"},
                    {"schema": 1, "engine": "other", "state": "limited", "until": NOW + 9, "retry_after": NOW,
                     "observed_at": NOW, "cause": "outage"},
                    {"schema": 1, "engine": "e1", "state": "limited", "until": NOW + 9e9, "retry_after": NOW,
                     "observed_at": NOW + 9e8, "cause": "outage"}):
            r, _, warnings = registry()
            r.store.data["latch/e1"] = bad
            s = r.status("e1")
            self.assertEqual(s.state, "up", bad)
            self.assertIn("treated as not latched", s.warning)
            self.assertEqual(len(warnings), 1)

    def test_unreadable_store_reads_as_not_latched(self):
        class Broken(av.MemoryStore):
            def get(self, key):
                raise OSError("no such device")

        r = av.Registry(Broken(), clock=h.Clock())
        s = r.status("e1")
        self.assertEqual(s.state, "up")
        self.assertIn("unreadable", s.warning)

    def test_reader_clamps_a_far_future_until(self):
        r, clock, _ = registry()
        r.store.data["latch/e1"] = {
            "schema": 1, "engine": "e1", "state": "limited", "until": NOW + 10 * 365 * 86400,
            "retry_after": NOW + 60, "observed_at": NOW, "cause": "usage_limit", "source": "x", "evidence": "",
        }
        self.assertEqual(r.status("e1").until, NOW + av.MAX_LATCH_S)
        clock.advance(av.MAX_LATCH_S)
        self.assertEqual(r.status("e1").state, "up")  # a mis-parsed reset time cannot park an engine

    def test_writer_clamps_and_defaults_to_a_short_ttl(self):
        r, _, _ = registry()
        self.assertEqual(r.set("e1", "limited", "usage_limit", "a", until=NOW + 1e9)["until"], NOW + av.MAX_LATCH_S)
        self.assertEqual(r.set("e2", "limited", "auth", "a")["until"], NOW + av.DEFAULT_TTL_S)
        # A reset time already in the past is a mis-parse: short TTL, not "already over".
        self.assertEqual(r.set("e3", "limited", "auth", "a", until=NOW - 5)["until"], NOW + av.DEFAULT_TTL_S)
        self.assertEqual(r.set("e4", "limited", "auth", "a", until=float("nan"))["until"], NOW + av.DEFAULT_TTL_S)

    def test_evidence_is_one_short_line(self):
        r, _, _ = registry()
        rec = r.set("e1", "limited", "outage", "a", evidence="line one\nline two\x00" + "x" * 500)
        self.assertLessEqual(len(rec["evidence"]), av.EVIDENCE_MAX)
        self.assertNotIn("\n", rec["evidence"])


class Merge(unittest.TestCase):
    def test_shorter_limit_from_another_source_keeps_the_longer_until(self):
        r, clock, _ = registry()
        r.set("e1", "limited", "usage_limit", "probe", until=NOW + 7200)
        clock.advance(10)
        kept = r.set("e1", "limited", "usage_limit", "dispatcher", until=NOW + 600)
        self.assertEqual(kept["until"], NOW + 7200)
        self.assertEqual(kept["source"], "dispatcher")

    def test_same_source_may_shorten_its_own_limit(self):
        r, clock, _ = registry()
        r.set("e1", "limited", "usage_limit", "probe", until=NOW + 7200)
        clock.advance(10)
        self.assertEqual(r.set("e1", "limited", "usage_limit", "probe", until=NOW + 600)["until"], NOW + 600)

    def test_longer_limit_replaces(self):
        r, clock, _ = registry()
        r.set("e1", "limited", "usage_limit", "probe", until=NOW + 600)
        clock.advance(10)
        self.assertEqual(r.set("e1", "limited", "usage_limit", "other", until=NOW + 7200)["until"], NOW + 7200)

    def test_degraded_never_replaces_a_live_limit(self):
        r, clock, _ = registry()
        r.set("e1", "limited", "usage_limit", "probe", until=NOW + 7200)
        clock.advance(10)
        self.assertEqual(r.set("e1", "degraded", "timeout_burst", "dispatcher")["state"], "limited")
        self.assertEqual(r.status("e1").state, "limited")

    def test_older_observation_loses(self):
        old = {"schema": 1, "engine": "e", "state": "limited", "until": 50.0, "retry_after": 1.0,
               "observed_at": 5.0, "cause": "outage", "source": "a"}
        new = dict(old, observed_at=9.0, until=60.0)
        self.assertIs(av.merge(new, old), new)
        self.assertIs(av.merge(old, new), new)
        self.assertIs(av.merge(None, new), new)


class Recovery(unittest.TestCase):
    def test_operator_clear(self):
        r, _, _ = registry()
        r.set("e1", "limited", "usage_limit", "probe", until=NOW + 7200)
        self.assertTrue(r.clear("e1"))
        self.assertEqual(r.status("e1").state, "up")
        self.assertFalse(r.clear("e1"))

    def test_canary_is_half_open_and_claimed_once(self):
        r, clock, _ = registry()
        r.set("e1", "limited", "usage_limit", "probe", until=NOW + 5 * 3600)
        self.assertFalse(r.status("e1").canary_due)
        self.assertFalse(r.claim_canary("e1"))
        clock.advance(av.CANARY_AFTER_S)
        self.assertTrue(r.status("e1").canary_due)
        self.assertTrue(r.claim_canary("e1"))
        self.assertFalse(r.claim_canary("e1"))  # one canary, not a stampede
        self.assertEqual(r.status("e1").state, "limited")
        clock.advance(av.MAX_GAP_S)
        self.assertTrue(r.claim_canary("e1"))  # the first canary never reported back

    def test_success_clears_limited_only_when_it_was_the_canary(self):
        r, _, _ = registry()
        r.set("e1", "limited", "usage_limit", "probe", until=NOW + 7200)
        self.assertFalse(r.note_success("e1"))
        self.assertEqual(r.status("e1").state, "limited")
        self.assertTrue(r.note_success("e1", canary=True))
        self.assertEqual(r.status("e1").state, "up")

    def test_success_clears_degraded(self):
        r, _, _ = registry()
        r.set("e1", "degraded", "timeout_burst", "dispatcher")
        self.assertTrue(r.note_success("e1"))
        self.assertEqual(r.status("e1").state, "up")

    def test_degraded_expires_at_max_gap(self):
        r, clock, _ = registry()
        r.set("e1", "degraded", "timeout_burst", "dispatcher")
        clock.advance(av.MAX_GAP_S)
        self.assertEqual(r.status("e1").state, "up")

    def test_failure_burst_marks_degraded_and_old_failures_age_out(self):
        r, clock, _ = registry()
        self.assertIsNone(r.note_failure("e1", "d"))
        self.assertIsNone(r.note_failure("e1", "d"))
        clock.advance(av.BURST_WINDOW_S + 1)
        self.assertIsNone(r.note_failure("e1", "d"))  # the first two no longer count
        self.assertIsNone(r.note_failure("e1", "d"))
        rec = r.note_failure("e1", "d")
        self.assertEqual((rec["state"], rec["cause"]), ("degraded", "timeout_burst"))

    def test_earliest_recovery_and_records(self):
        r, _, _ = registry()
        r.set("e1", "limited", "usage_limit", "probe", until=NOW + 7200)
        r.set("e2", "limited", "usage_limit", "probe", until=NOW + 600)
        r.set("e3", "degraded", "timeout_burst", "d")
        self.assertEqual(r.earliest_recovery(["e1", "e2", "e3", "e4"]), NOW + 600)
        self.assertIsNone(r.earliest_recovery(["e4"]))
        self.assertEqual(sorted(x["engine"] for x in r.records()), ["e1", "e2", "e3"])


SIGNATURES = [
    {"pattern": r"usage limit reached.*?try again in (?P<reset>\d+) seconds", "cause": "usage_limit", "reset": "seconds"},
    {"pattern": r"quota resets at (?P<reset>\S+)", "cause": "usage_limit", "reset": "iso"},
    {"pattern": r"401 unauthorized", "cause": "auth"},
    {"pattern": r"(unclosed", "cause": "outage"},
    {"pattern": r"anything", "cause": "not-a-cause"},
]
# Synthetic tails in the shape of a CLI failure. The deployment ships recorded real ones with its
# own signature table; none belong in the shared tree.
LIMIT_TAIL = "ERROR: usage limit reached for this plan; try again in 5400 seconds\nexit status 1"
ISO_TAIL = "error: quota resets at 2027-01-15T12:00:00Z"
OTHER_TAIL = "ERROR: tool call failed: file not found: limits.md\nexit status 1"


class Detector(unittest.TestCase):
    def test_limit_failure_latches_with_the_parsed_reset(self):
        hit = av.detect(LIMIT_TAIL, SIGNATURES, NOW)
        self.assertEqual((hit["cause"], hit["until"]), ("usage_limit", NOW + 5400))
        self.assertNotIn("exit status", hit["evidence"])
        self.assertEqual(av.detect(ISO_TAIL, SIGNATURES, NOW)["until"], datetime(2027, 1, 15, 12, tzinfo=timezone.utc).timestamp())

    def test_similar_non_limit_failure_does_not_latch(self):
        self.assertIsNone(av.detect(OTHER_TAIL, SIGNATURES, NOW))

    def test_never_guesses_from_a_bare_exit_code(self):
        for tail in ("", "   ", None, 1, "exit status 1"):
            self.assertIsNone(av.detect(tail, SIGNATURES, NOW), tail)
        self.assertIsNone(av.detect(LIMIT_TAIL, [], NOW))
        self.assertIsNone(av.detect(LIMIT_TAIL, None, NOW))

    def test_unparsed_reset_time_is_none_so_the_writer_uses_a_short_ttl(self):
        hit = av.detect("quota resets at teatime", SIGNATURES, NOW)
        self.assertIsNone(hit["until"])
        self.assertEqual(av.detect("HTTP 401 unauthorized", SIGNATURES, NOW), {"cause": "auth", "until": None, "evidence": "401 unauthorized"})


if __name__ == "__main__":
    unittest.main()
