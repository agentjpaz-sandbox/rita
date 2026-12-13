"""Unit tests for the shared channel code: redaction, transport, contract and the approval rule."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from rita_channel import approval, redact  # noqa: E402
from rita_channel.contract import ChannelError, code_digest, normalize_code, render, validate_poll, validate_send  # noqa: E402
from rita_channel.testing import FakeApi, FakeClock, InProcessTransport, LoopbackServer, json_response  # noqa: E402
from rita_channel.transport import Client, RateLimited, Response, RetryPolicy, TransportError, UrllibTransport, check_url, retry_after_seconds  # noqa: E402

A = "A" * 4


class Redaction(unittest.TestCase):
    CASES = {
        "aws-access-key": "AKIA" + "ABCDEFGHIJKLMNOP",
        "forge-token": "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2",
        "chat-token": "xoxb-" + "1234567890-abcdefghij",
        "jwt": "eyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeKKF2QT4",
        "model-key": "sk-" + "abcdefghijklmnop1234",
        "email": "person" + "@" + "example.com",
        "private-key": "-----BEGIN RSA PRIVATE KEY-----\nMIIB\n-----END RSA PRIVATE KEY-----",
        "chat-webhook": "https://hooks.slack.com/services/T000/B000/XXXX",
    }

    def test_each_shape_is_replaced_and_nothing_is_left(self):
        for kind, value in self.CASES.items():
            clean, kinds = redact.redact(f"before {value} after")
            self.assertNotIn(value, clean, kind)
            self.assertIn(kind, kinds)
            self.assertEqual(redact.findings(clean), [], clean)
            self.assertTrue(clean.startswith("before [redacted:") and clean.endswith(" after"), clean)

    def test_value_only_is_replaced_where_a_name_helps(self):
        clean, _ = redact.redact("API_TOKEN=abc123secretvalue and postgres://app:hunter2@db/x and Authorization: Bearer abcdefghijkl0123456789")
        self.assertEqual(clean, "API_TOKEN=[redacted:assigned-secret] and postgres://app:[redacted:url-credentials]@db/x and Authorization: Bearer [redacted:bearer]")

    def test_literals_long_secrets_and_core_tokens(self):
        clean, kinds = redact.redact("tok plain-literal-value and aB3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0dF3 and <secret:aws-access-key:3fa9c1> <EMAIL:0a1b2c3d>", literals=("plain-literal-value",))
        self.assertEqual(clean, "tok [redacted:secret] and [redacted:long-secret] and <secret:aws-access-key:3fa9c1> <EMAIL:0a1b2c3d>")
        self.assertEqual(kinds, ["long-secret", "secret"])

    def test_ordinary_text_is_left_alone(self):
        for text in ("Grant token: deploy to staging", "token authentication-required", "commit 0123456789abcdef0123456789abcdef01234567",
                     "the password policy changed", "Code: 7K3F-9QXD (one use)", "see docs/rfcs/0001-rta-control-plane.md", ""):
            self.assertEqual(redact.redact(text), (text, []), text)

    def test_findings_reports_kinds_never_values(self):
        value = self.CASES["aws-access-key"]
        self.assertEqual(redact.findings(f"x {value}"), ["aws-access-key"])


class Fake(FakeApi):
    def route(self, method, path, query, payload, headers):
        return json_response(200, {"ok": True})


class TransportRules(unittest.TestCase):
    def test_only_https_to_the_provider_or_loopback(self):
        hosts = ("slack.com",)
        for good in ("https://slack.com/api/x", "https://files.slack.com/x", "http://127.0.0.1:9/api", "http://localhost:9/"):
            check_url(good, hosts)
        for bad in ("http://slack.com/api", "https://notslack.com/api", "https://slack.com.example.org/", "https://example.org/", "file:///etc/passwd",
                    "ftp://127.0.0.1/", "https://slack.com@example.org/", "http://127.0.0.1.example.org/"):
            with self.assertRaises(TransportError, msg=bad):
                check_url(bad, hosts)

    def test_real_transport_refuses_other_hosts_before_any_connection(self):
        with self.assertRaises(TransportError):
            UrllibTransport(("slack.com",)).request("GET", "https://example.org/")

    def test_real_transport_over_loopback_and_no_redirects(self):
        hits = []

        class Redirecting(FakeApi):
            def route(self, method, path, query, payload, headers):
                hits.append(path)
                if path == "/start":
                    return Response(302, {"Location": "/elsewhere"}, b"")
                return json_response(200, {"ok": True, "echo": payload})

        with LoopbackServer(Redirecting("t")) as server:
            t = UrllibTransport(("slack.com",))
            r = t.request("POST", server.url + "/x", {"Content-Type": "application/json"}, b'{"a": 1}')
            self.assertEqual((r.status, r.json()["echo"]), (200, {"a": 1}))
            r = t.request("GET", server.url + "/start")
            self.assertEqual(r.status, 302)
            self.assertEqual(hits, ["/x", "/start"])  # the redirect target was never requested
            closed = server.url
        with self.assertRaises(TransportError):
            UrllibTransport(()).request("GET", closed + "/x", timeout=2)

    def test_retry_after_sources(self):
        self.assertEqual(retry_after_seconds(json_response(429, {"retry_after": 0.25})), 0.25)
        self.assertEqual(retry_after_seconds(json_response(429, {}, {"Retry-After": "3"})), 3.0)
        self.assertEqual(retry_after_seconds(json_response(429, {}, {"X-RateLimit-Reset-After": "1.5"})), 1.5)
        self.assertIsNone(retry_after_seconds(Response(429, {"Retry-After": "soon"}, b"not json")))
        self.assertIsNone(retry_after_seconds(json_response(429, {"retry_after": -1})))

    def client(self, fake, **policy):
        self.clock = FakeClock()
        self.transport = InProcessTransport(fake)
        return Client(self.transport, RetryPolicy(**policy), self.clock.sleep)

    def test_backoff_doubles_and_is_capped(self):
        fake = Fake("t")
        fake.script(*[json_response(500, {}) for _ in range(5)])
        r = self.client(fake, attempts=6, base=1, cap=4, budget=100).request("GET", "https://x/")
        self.assertEqual(r.status, 200)
        self.assertEqual(self.clock.sleeps, [1, 2, 4, 4, 4])

    def test_last_server_error_is_returned_not_hidden(self):
        fake = Fake("t")
        fake.script(*[json_response(500, {}) for _ in range(9)])
        self.assertEqual(self.client(fake, attempts=3).request("GET", "https://x/").status, 500)
        self.assertEqual(len(fake.calls), 3)

    def test_connection_failure_retries_reads_but_not_writes(self):
        fake = Fake("t")
        client = self.client(fake, attempts=3)
        self.transport.down = True
        with self.assertRaises(TransportError):
            client.request("GET", "https://x/")
        self.assertEqual(client.requests, 3)
        client = self.client(fake, attempts=3)
        self.transport.down = True
        with self.assertRaises(TransportError):
            client.request("POST", "https://x/", idempotent=False)
        self.assertEqual((client.requests, self.clock.sleeps), (1, []))

    def test_total_wait_is_bounded_by_the_budget(self):
        fake = Fake("t")
        fake.script(*[json_response(429, {"retry_after": 8}) for _ in range(9)])
        client = self.client(fake, attempts=9, budget=20)
        with self.assertRaises(RateLimited) as caught:
            client.request("POST", "https://x/", idempotent=False)
        self.assertEqual(caught.exception.retry_after, 8)
        self.assertEqual(self.clock.sleeps, [8, 8])


OPTIONS = [{"id": "approve", "label": "Approve"}, {"id": "deny", "label": "Deny"}]


def ask_args(**ask):
    return {"id": "m1", "kind": "grant_ask", "title": "deploy", "ask": dict({"ask_id": "a1", "code": "7K3F-9QXD", "options": OPTIONS, "expires_at": 2e9}, **ask)}


class Contract(unittest.TestCase):
    def bad(self, args, fn=validate_send):
        with self.assertRaises(ChannelError) as caught:
            fn(args)
        self.assertEqual(caught.exception.code, "bad_request")

    def test_send_validation(self):
        self.assertEqual(validate_send({"id": "n", "kind": "info", "title": "t"})["severity"], "info")
        self.assertEqual(validate_send(ask_args())["ask"]["options"], OPTIONS)
        for args in ([], {"id": "n", "kind": "info"}, {"id": "", "kind": "info", "title": "t"}, {"id": "n", "kind": "info", "title": "t", "severity": "loud"},
                     {"id": "n", "kind": "info", "title": 5}, {"id": "n", "kind": "info", "title": "t", "ask": ask_args()["ask"]},
                     {"id": "n", "kind": "grant_ask", "title": "t"}, {"id": "n/../x", "kind": "info", "title": "t"}):
            self.bad(args)

    def test_ask_validation(self):
        for ask in ({"code": "123"}, {"code": "abc def!"}, {"code": 123456}, {"options": []}, {"options": [{"id": "a"}] * 2}, {"options": "approve"},
                    {"options": [{"id": "a", "label": "x"}, {"id": "b", "label": "X"}]}, {"options": [{"id": "a", "label": "<@U1>"}]},
                    {"expires_at": "soon"}, {"expires_at": True}, {"ask_id": "bad id"}, {"extra": 1}):
            self.bad(ask_args(**ask))

    def test_poll_validation(self):
        self.assertEqual(validate_poll({"ask_id": "a1"}), {"ask_id": "a1"})
        for args in ({}, {"ask_id": "a1", "code": "x"}, {"ask_id": "a1", "operators": ["U1"]}, "a1"):
            self.bad(args, validate_poll)

    def test_code_digest_is_bound_to_the_ask(self):
        self.assertEqual(normalize_code(" 7k3f-9qxd "), "7K3F9QXD")
        self.assertEqual(code_digest("a1", "7k3f 9qxd"), code_digest("a1", "7K3F-9QXD"))
        self.assertNotEqual(code_digest("a1", "7K3F-9QXD"), code_digest("a2", "7K3F-9QXD"))

    def test_render(self):
        msg = validate_send(dict(ask_args(), body="why", action="rita grant approve a1", severity="critical"))
        text = render(msg, 3000)
        self.assertEqual(text.splitlines()[0], "[critical] Grant request: deploy")
        for part in ("why", "Action: rita grant approve a1", "Options: Approve | Deny", "example: Approve 7K3F-9QXD", "Code: 7K3F-9QXD (one use; expires 2033-05-18 03:33 UTC)"):
            self.assertIn(part, text)
        msg["body"] = "x" * 5000
        cut = render(msg, 600)
        self.assertLessEqual(len(cut), 600)
        self.assertIn("Code: 7K3F-9QXD", cut)
        self.assertIn("the full text is in the console", cut)


class ApprovalRule(unittest.TestCase):
    def setUp(self):
        self.ask = {"ask_id": "a1", "channel_msg_id": "100", "code_digest": code_digest("a1", "7K3F-9QXD"), "options": OPTIONS, "posted_at": 100.0, "seen": []}
        self.n = 100

    def msg(self, sender, text, reply_to="100", **kw):
        self.n += 1
        return approval.Message(str(self.n), sender, text, float(self.n), reply_to, **kw)

    def run_rule(self, messages, reactions=(), operators=("op",), used=()):
        return approval.evaluate(self.ask, messages, reactions, operators, lambda mid: mid in used)

    def test_parse(self):
        self.assertEqual(approval.parse("approve 7K3F-9QXD", OPTIONS), ("approve", "7K3F-9QXD"))
        self.assertEqual(approval.parse(" `Deny`  *x1* ", OPTIONS), ("deny", "x1"))
        self.assertEqual(approval.parse("7K3F-9QXD", OPTIONS), (None, "7K3F-9QXD"))
        for text in ("", "yes please 7K3F-9QXD", "approve", "7K3F-9QXD approve"):
            option, code = approval.parse(text, OPTIONS)
            self.assertIsNone(option, text)
        self.assertEqual(approval.parse("Hold on 123456", [{"id": "hold", "label": "Hold on"}])[0], "hold")

    def test_every_condition_is_needed(self):
        good = self.msg("op", "approve 7K3F-9QXD")
        self.assertEqual(self.run_rule([good]).answer["option_id"], "approve")
        cases = {
            "sender_not_allowed": dict(messages=[self.msg("other", "approve 7K3F-9QXD")]),
            "wrong_code": dict(messages=[self.msg("op", "approve 7K3F-9QXE")]),
            "not_a_reply": dict(messages=[self.msg("op", "approve 7K3F-9QXD", reply_to=None)]),
            "not_an_answer": dict(messages=[self.msg("op", "ok approve 7K3F-9QXD")]),
            "replayed": dict(messages=[good], used={good.message_id}),
        }
        for reason, kw in cases.items():
            out = self.run_rule(**kw)
            self.assertIsNone(out.answer, reason)
            self.assertEqual([r["reason"] for r in out.refused], [reason])
        self.assertIsNone(self.run_rule([good], operators=()).answer)
        self.assertIsNone(self.run_rule([self.msg("op", "approve 7K3F-9QXD", is_bot=True)]).answer)
        self.assertIsNone(self.run_rule([approval.Message("99", "op", "approve 7K3F-9QXD", 50.0, "100")]).answer)  # older than the ask

    def test_reaction_names(self):
        self.assertEqual(approval.reaction_option("one", OPTIONS), "approve")
        self.assertEqual(approval.reaction_option("-1", OPTIONS), "deny")
        self.assertEqual(approval.Reaction("op", "+1::skin-tone-3").name, "+1")
        self.assertIsNone(approval.reaction_option("three", OPTIONS))
        self.assertIsNone(approval.reaction_option("tada", OPTIONS))


if __name__ == "__main__":
    unittest.main()
