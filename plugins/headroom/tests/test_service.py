"""The wired router: modes, the shadow record, and the invariants the design calls T3 and T7."""
import unittest
from unittest import mock

import helpers as h
from headroom import availability as av
from headroom import pools as pl
from headroom import record

NOW = h.NOW


class FakeDispatcher:
    """Counts attempts per engine. Stands in for whatever would run the task."""

    def __init__(self):
        self.attempts = {}

    def run(self, decision):
        if decision is not None and not decision.denied:
            self.attempts[decision.pool] = self.attempts.get(decision.pool, 0) + 1


def second_invocation_attempts(svc, engine):
    """First invocation hits a limit at `engine` and latches it; return how many attempts the
    second invocation makes there. The invariant is zero."""
    dispatcher = FakeDispatcher()
    first, _ = svc.decide("build")
    dispatcher.run(first)
    assert first.pool == engine, first
    svc.registry.set(engine, "limited", "usage_limit", "dispatcher", until=NOW + 3600)
    before = dispatcher.attempts.get(engine, 0)
    second, _ = svc.decide("build")
    dispatcher.run(second)
    return dispatcher.attempts.get(engine, 0) - before


class Deciding(unittest.TestCase):
    def test_a_decision_is_recorded_without_task_text(self):
        svc = h.service()
        decision, row = svc.decide("build", session="s1", task={"description": "fix", "prompt": "the secret plan"})
        self.assertEqual(decision.pool, "plan-a")
        self.assertEqual(svc.log.rows, [row])
        self.assertEqual((row["pool"], row["model"], row["session"]), ("plan-a", "balanced", "s1"))
        self.assertEqual(row["task_sha"], record.task_sha("fix", "the secret plan"))
        self.assertNotIn("secret plan", repr(row))
        self.assertTrue(row["readings"]["plan-a"]["fresh"])

    def test_no_readings_at_all_is_a_recorded_deny(self):
        svc = h.service(docs={})
        decision, row = svc.decide("build")
        self.assertTrue(decision.denied)
        self.assertIsNone(record.to_decision_v1(decision))
        self.assertEqual(len(row["skipped"]), 3)
        self.assertFalse(row["readings"]["plan-a"]["reachable"])

    def test_a_failure_is_recorded_and_alerted_never_raised(self):
        svc = h.service(cfg={"task_kinds": {}})
        decision, row = svc.decide("build")
        self.assertIsNone(decision)
        self.assertIn("task_kinds is empty", row["error"])
        self.assertEqual(len(svc.alerts), 1)

        class BadLog:
            def append(self, row):
                raise OSError("full")

        svc = h.service()
        svc.log = BadLog()
        self.assertEqual(svc.decide("build")[0].pool, "plan-a")
        self.assertIn("decision log", svc.alerts[-1])

    def test_overrides_profile_pin_and_request_demotion(self):
        svc = h.service(cfg=h.config(override={"kind": "pin", "pool": "sub-b", "model": "deep"}))
        self.assertEqual(svc.decide("build")[0].reason, "pin:profile")
        svc = h.service()
        decision, row = svc.decide("build", override={"kind": "pin", "pool": "sub-b", "model": "deep"})
        self.assertEqual(decision.reason, "admit prefer:request")
        self.assertTrue(any("demoted" in w for w in row["warnings"]))
        decision, _ = svc.decide("build", override={"kind": "nonsense"})
        self.assertEqual(decision.pool, "plan-a")

    def test_canary_is_claimed_only_for_listed_kinds(self):
        for kinds, expect in (([], "sub-b"), (["other"], "sub-b"), (["build"], "plan-a")):
            clock = h.Clock()
            svc = h.service(cfg=h.config(canary_kinds=kinds), clock=clock)
            svc.registry.set("plan-a", "limited", "usage_limit", "probe", until=NOW + 5 * 3600)
            clock.advance(av.CANARY_AFTER_S)
            for doc in svc.reader.docs.values():
                for key in ("fetched_at", "checked_at"):
                    if key in doc:
                        doc[key] = clock.now
            decision, _ = svc.decide("build")
            self.assertEqual(decision.pool, expect, kinds)
            self.assertEqual(decision.canary, expect == "plan-a")
        self.assertEqual(svc.decide("build")[0].pool, "sub-b")  # the one canary slot is taken

    def test_decision_v1_shape(self):
        svc = h.service(docs=dict(h.all_docs(), **{"plan-a": None}))
        decision, _ = svc.decide("build")
        v1 = record.to_decision_v1(decision, ms=1.23456)
        self.assertEqual((v1["v"], v1["route"], v1["layer"], v1["kind"], v1["pool"]), (1, "deep", "headroom", "build", "sub-b"))
        self.assertEqual(v1["alternatives"], ["balanced"])
        self.assertTrue(v1["reason"].startswith("headroom: admit"))
        self.assertNotIn("confidence", v1)
        self.assertEqual(v1["ms"], 1.235)
        self.assertTrue(all(isinstance(a, str) for a in v1["alternatives"]))

    def test_status(self):
        svc = h.service()
        svc.registry.set("plan-a", "limited", "usage_limit", "probe")
        st = svc.status()
        self.assertEqual(set(st["pools"]), {"plan-a", "sub-b", "local-c"})
        self.assertEqual([r["engine"] for r in st["latches"]], ["plan-a"])


class Invariants(unittest.TestCase):
    def test_second_invocation_makes_zero_attempts_at_the_limited_engine(self):
        self.assertEqual(second_invocation_attempts(h.service(), "plan-a"), 0)

    def test_recovery_without_restart(self):
        clock = h.Clock()
        svc = h.service(clock=clock)
        svc.registry.set("plan-a", "limited", "usage_limit", "probe", until=NOW + 600)
        self.assertEqual(svc.decide("build")[0].pool, "sub-b")
        svc.registry.clear("plan-a")  # operator or poller
        self.assertEqual(svc.decide("build")[0].pool, "plan-a")
        svc.registry.set("plan-a", "limited", "usage_limit", "probe", until=NOW + 600)
        clock.advance(600)  # by the clock alone
        svc.reader.docs["plan-a"] = h.plan_doc(age=-600)
        self.assertEqual(svc.decide("build")[0].pool, "plan-a")

    # Seeded red: break each reader on purpose and watch the invariant fail. If one of these
    # stops failing, the guard above it has stopped guarding.

    def test_red_when_the_latch_reader_ignores_records(self):
        with mock.patch.object(av.Registry, "status", lambda self, engine, now=None: av.Status(engine)):
            self.assertEqual(second_invocation_attempts(h.service(), "plan-a"), 1)

    def test_red_when_the_latch_is_never_written(self):
        with mock.patch.object(av.MemoryStore, "put", lambda self, key, value: None):
            self.assertEqual(second_invocation_attempts(h.service(), "plan-a"), 1)

    def test_red_when_route_ignores_the_latch(self):
        with mock.patch.object(av.Registry, "snapshot", lambda self, engines, now=None: {}):
            self.assertEqual(second_invocation_attempts(h.service(), "plan-a"), 1)

    def test_red_when_a_missing_reading_is_treated_as_headroom(self):
        svc = h.service(docs={})
        self.assertTrue(svc.decide("build")[0].denied)
        optimistic = lambda name, kind, note="": h.state(name, kind, used=0.0)  # noqa: E731
        with mock.patch.object(pl, "unreachable", optimistic):
            self.assertEqual(h.service(docs={}).decide("build")[0].pool, "plan-a")

    def test_red_when_staleness_is_ignored(self):
        old = dict(h.all_docs(), **{"plan-a": h.plan_doc(age=7200)})
        self.assertEqual(h.service(docs=old).decide("build")[0].pool, "sub-b")
        with mock.patch.object(pl, "_fresh", lambda at, now, max_age_s: True):
            self.assertEqual(h.service(docs=old).decide("build")[0].pool, "plan-a")


if __name__ == "__main__":
    unittest.main()
