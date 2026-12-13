"""The conformance suite every channel runs against its own fake provider.

A channel's test module does:

    class SlackConformance(ChannelConformance, unittest.TestCase):
        provider_cls, fake_cls, main = Slack, FakeSlack, ".../plugins/slack/main.py"
        CHANNEL, OPERATOR, OPERATOR2, STRANGER = "C0123ABCD", "U0OPER001", "U0OPER002", "U0STRANGE"

The fake needs: token, calls, wire(), script(), bot_posts(), inject_reply(channel, ask_msg_id, user,
text), inject_message(channel, user, text). No test here makes a real Slack or Discord call.
"""
import ast
import json
import os
import socket
import subprocess
import sys
from unittest import mock

from . import redact
from .service import Service
from .shim import invoke
from .testing import FakeClock, InProcessTransport, LoopbackServer, MemoryStore, StubSecrets, json_response
from .transport import RetryPolicy

CODE = "7K3F-9QXD"
OPTIONS = [{"id": "approve", "label": "Approve"}, {"id": "deny", "label": "Deny"}]
FAKE_AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
FAKE_MAIL = "someone" + "@" + "example.com"
CORE_TOKEN = "<secret:aws-access-key:3fa9c1>"


def listening_inodes():
    out = set()
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name) as f:
                rows = f.read().splitlines()[1:]
        except OSError:
            continue
        out.update(r.split()[9] for r in rows if len(r.split()) > 9 and r.split()[3] == "0A")
    return out


def listening_sockets(pid):
    """Inodes of TCP sockets this process holds in the listening state (Linux)."""
    mine = set()
    for fd in os.listdir(f"/proc/{pid}/fd"):
        try:
            link = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        if link.startswith("socket:["):
            mine.add(link[8:-1])
    return mine & listening_inodes()


class ChannelHarness:
    """Set-up and helpers; a channel's own extra tests use this without the shared cases."""

    provider_cls = None
    fake_cls = None
    main = ""
    CHANNEL = OPERATOR = OPERATOR2 = STRANGER = ""

    def setUp(self):
        self.fake = self.fake_cls()
        self.transport = InProcessTransport(self.fake)
        self.clock = FakeClock()
        self.store = MemoryStore()
        self.secrets = StubSecrets({self.provider_cls.secret: self.fake.token})
        self.config = {"channel": self.CHANNEL, "operators": [self.OPERATOR, self.OPERATOR2]}

    def service(self, policy=None, **config):
        return Service(self.provider_cls, dict(self.config, **config), self.secrets, self.store, self.transport,
                       clock=self.clock, sleep=self.clock.sleep, policy=policy)

    def notice(self, service=None, **kw):
        args = {"id": "n-1", "kind": "alert", "severity": "warning", "title": "Disk is filling", "body": "92% used on the build volume."}
        args.update(kw)
        return (service or self.service()).send(args)

    def ask(self, ask_id="ask-1", code=CODE, ttl=600, service=None, **kw):
        args = {"id": "m-" + ask_id, "kind": "grant_ask", "title": "deploy to staging", "body": "The agent asks for the deploy grant.",
                "ask": {"ask_id": ask_id, "code": code, "options": OPTIONS, "expires_at": self.clock() + ttl}}
        args.update(kw)
        result = (service or self.service()).send(args)
        self.assertTrue(result["delivered"], result)
        return result["channel_msg_id"]

    def poll(self, ask_id="ask-1", service=None):
        return (service or self.service()).poll({"ask_id": ask_id})

    def reasons(self, result):
        return [r["reason"] for r in result["refused"]]

    def text_of(self, message_id):
        return next(p["text"] for p in self.fake.bot_posts() if p["id"] == message_id)


class ChannelConformance(ChannelHarness):
    # -- channel.send: notices ----------------------------------------------------------------

    def test_send_delivers_each_kind_of_notice(self):
        for i, kind in enumerate(("deny", "gate_verdict", "alert", "info")):
            result = self.notice(id=f"n-{i}", kind=kind, title=f"title {kind}")
            self.assertTrue(result["delivered"])
            self.assertEqual(result["channel"], self.CHANNEL)
            self.assertIn(f"title {kind}", self.text_of(result["channel_msg_id"]))
        self.assertEqual(len(self.fake.bot_posts()), 4)

    def test_send_refuses_unknown_kind_and_unknown_arguments(self):
        service = self.service()
        for bad in ({"kind": "transcript"}, {"operators": [self.STRANGER]}, {"token": "x"}, {"ask": {}}):
            out = invoke(service, "channel.send", dict({"id": "n", "kind": "info", "title": "t"}, **bad))
            self.assertEqual(out["error"]["code"], "bad_request", bad)
        self.assertEqual(self.fake.calls, [])

    def test_secrets_are_redacted_before_they_leave(self):
        body = f"key {FAKE_AWS} mail {FAKE_MAIL} DB_PASSWORD=hunter2hunter2 bot token {self.fake.token} masked {CORE_TOKEN}"
        result = self.notice(body=body)
        self.assertTrue(result["delivered"])
        wire = "\n".join(c["raw"] for c in self.fake.calls)
        for raw in (FAKE_AWS, FAKE_MAIL, "hunter2hunter2", self.fake.token):
            self.assertNotIn(raw, wire)
        self.assertIn("aws-access-key", result["redacted"])
        text = self.text_of(result["channel_msg_id"])
        self.assertIn("[redacted:aws-access-key]", text)
        # What the core's masker already replaced is carried as it is.
        self.assertIn(self.provider_cls(None, "", "x").escape(CORE_TOKEN), text)

    def test_seeded_red_unredacted_secret_is_not_sent(self):
        # Break the redactor on purpose: the leak check must stop the message on its own.
        with mock.patch.object(redact, "redact", lambda text, literals=(): (text, [])):
            result = self.notice(body=f"key {FAKE_AWS}")
        self.assertFalse(result["delivered"])
        self.assertEqual(result["error"]["code"], "leak")
        self.assertNotIn(FAKE_AWS, json.dumps(result))
        self.assertEqual(self.fake.calls, [])

    def test_token_comes_from_the_resolver_never_from_the_environment(self):
        names = {k: "env-token-must-not-be-used" for k in ("SLACK_BOT_TOKEN", "SLACK_TOKEN", "DISCORD_BOT_TOKEN", "DISCORD_TOKEN", "BOT_TOKEN")}
        with mock.patch.dict(os.environ, names):
            self.assertTrue(self.notice()["delivered"])
        self.assertEqual(self.secrets.resolved, [self.provider_cls.secret])
        self.assertIn(self.fake.token, self.fake.calls[0]["headers"]["authorization"])
        self.assertNotIn("env-token", self.fake.wire() + json.dumps(self.fake.calls[0]["headers"]))
        # The token travels in the Authorization header only: never in a URL or a body.
        self.assertNotIn(self.fake.token, self.fake.wire())

    def test_seeded_red_missing_or_wrong_token(self):
        self.secrets.values.clear()
        out = invoke(self.service(), "channel.send", {"id": "n", "kind": "info", "title": "t"})
        self.assertEqual(out["error"]["code"], "no_token")
        self.assertEqual(self.fake.calls, [])
        self.secrets.values[self.provider_cls.secret] = "wrong-token-value-0001"
        result = self.notice()
        self.assertFalse(result["delivered"])
        self.assertEqual(result["error"]["code"], "invalid_auth")
        self.assertNotIn("wrong-token-value-0001", json.dumps(result))

    def test_plugin_sources_do_not_read_the_environment_or_listen(self):
        roots = [os.path.dirname(os.path.abspath(__file__)), os.path.dirname(os.path.abspath(self.main))]
        banned_imports = {"socket", "socketserver", "http.server", "asyncio", "ssl", "subprocess"}
        checked = 0
        for root in roots:
            for name in sorted(os.listdir(root)):
                if not name.endswith(".py") or name in ("testing.py", "conformance.py"):
                    continue
                with open(os.path.join(root, name)) as f:
                    tree = ast.parse(f.read())
                checked += 1
                for node in ast.walk(tree):
                    mods = []
                    if isinstance(node, ast.Import):
                        mods = [a.name for a in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        mods = [node.module or ""] + [f"{node.module}.{a.name}" for a in node.names]
                    self.assertFalse(banned_imports & set(mods), f"{name} imports {mods}")
                    self.assertFalse(any(m.endswith("testing") or m.endswith("conformance") for m in mods), f"{name} imports test code")
                    if isinstance(node, ast.Attribute):
                        self.assertNotIn(node.attr, ("environ", "getenv", "bind", "listen", "accept"), f"{name} uses .{node.attr}")
        self.assertGreaterEqual(checked, 9)
        self.assertIn("shim.py", os.listdir(roots[0]))

    def test_send_and_poll_never_bind_or_listen(self):
        with mock.patch.object(socket.socket, "bind", side_effect=AssertionError("bind")) as bind, \
             mock.patch.object(socket.socket, "listen", side_effect=AssertionError("listen")) as listen:
            self.notice()
            ask = self.ask()
            self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, f"approve {CODE}")
            self.assertEqual(self.poll()["state"], "answered")
        self.assertEqual(bind.call_count + listen.call_count, 0)

    def test_long_body_is_cut_and_an_ask_keeps_its_code(self):
        limit = self.provider_cls.limit
        result = self.notice(body="word " * 2000)
        text = self.text_of(result["channel_msg_id"])
        self.assertLessEqual(len(text), limit)
        self.assertIn("the full text is in the console", text)
        ask = self.ask(body="word " * 2000)
        text = self.text_of(ask)
        self.assertLessEqual(len(text), limit)
        self.assertIn(f"Code: {CODE}", text)

    def test_dedupe_updates_the_earlier_message(self):
        first = self.notice(dedupe_key="disk:build", body="92% used")
        second = self.notice(id="n-2", dedupe_key="disk:build", body="95% used")
        self.assertTrue(second["updated"])
        self.assertEqual(second["channel_msg_id"], first["channel_msg_id"])
        self.assertEqual(len(self.fake.bot_posts()), 1)
        self.assertIn("95% used", self.text_of(first["channel_msg_id"]))
        self.clock.now += 7200  # outside the window: a new message
        third = self.notice(id="n-3", dedupe_key="disk:build")
        self.assertNotIn("updated", third)
        self.assertEqual(len(self.fake.bot_posts()), 2)

    def test_named_target_must_be_in_the_profile(self):
        out = invoke(self.service(), "channel.send", {"id": "n", "kind": "info", "title": "t", "target": "elsewhere"})
        self.assertEqual(out["error"]["code"], "unknown_target")
        self.assertEqual(self.fake.calls, [])

    def test_api_url_cannot_point_the_token_at_another_host(self):
        for url in ("https://example.org/api", "http://" + self.provider_cls.hosts[0] + "/api", "https://evil" + self.provider_cls.hosts[0]):
            out = invoke(self.service(api_url=url), "channel.send", {"id": "n", "kind": "info", "title": "t"})
            self.assertEqual(out["error"]["code"], "bad_config", url)
        self.assertEqual(self.secrets.resolved, [])
        self.assertEqual(self.fake.calls, [])

    # -- rate limits, backoff, outages --------------------------------------------------------

    def test_rate_limit_waits_as_told_then_succeeds(self):
        self.fake.script(json_response(429, {"retry_after": 2.5, "ok": False, "error": "ratelimited"}, {"Retry-After": "2.5"}))
        self.assertTrue(self.notice()["delivered"])
        self.assertEqual(len(self.fake.calls), 2)
        self.assertEqual(self.clock.sleeps, [2.5])
        self.assertEqual(len(self.fake.bot_posts()), 1)

    def test_rate_limit_longer_than_the_budget_is_handed_back(self):
        self.fake.script(json_response(429, {"retry_after": 900}, {"Retry-After": "900"}))
        result = self.notice(service=self.service(policy=RetryPolicy(budget=20)))
        self.assertFalse(result["delivered"])
        self.assertEqual(result["error"]["code"], "rate_limited")
        self.assertEqual(result["error"]["retry_after"], 900)
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(len(self.fake.calls), 1)

    def test_endless_rate_limit_gives_up_within_the_attempt_limit(self):
        self.fake.script(*[json_response(429, {"retry_after": 1}, {"Retry-After": "1"}) for _ in range(10)])
        result = self.notice(service=self.service(policy=RetryPolicy(attempts=3)))
        self.assertEqual(result["error"]["code"], "rate_limited")
        self.assertEqual(len(self.fake.calls), 3)

    def test_server_error_on_a_post_is_not_retried_so_nothing_posts_twice(self):
        self.fake.script(json_response(502, {}))
        result = self.notice()
        self.assertFalse(result["delivered"])
        self.assertEqual(len(self.fake.calls), 1)

    def test_server_error_on_a_read_backs_off_and_retries(self):
        ask = self.ask()
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, f"approve {CODE}")
        before = len(self.fake.calls)
        self.fake.script(json_response(503, {}), json_response(503, {}))
        self.assertEqual(self.poll()["state"], "answered")
        self.assertEqual(self.clock.sleeps, [0.5, 1.0])
        self.assertGreaterEqual(len(self.fake.calls) - before, 3)

    def test_provider_down_fails_soft(self):
        ask = self.ask()
        self.transport.down = True
        result = self.notice()
        self.assertFalse(result["delivered"])
        self.assertEqual(result["error"]["code"], "unreachable")
        polled = self.poll()
        self.assertEqual((polled["state"], polled["error"]["code"]), ("pending", "unreachable"))
        self.assertNotIn("answer", polled)
        self.assertIsNotNone(ask)

    # -- asks and approvals -------------------------------------------------------------------

    def test_ask_shows_the_code_and_a_reply_from_an_operator_answers_it(self):
        ask = self.ask()
        self.assertIn(CODE, self.text_of(ask))
        self.assertEqual(self.poll()["state"], "pending")
        reply = self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, f"approve {CODE}")
        result = self.poll()
        self.assertEqual(result["state"], "answered")
        self.assertEqual(result["answer"], {"option_id": "approve", "sender": self.OPERATOR, "message_id": reply,
                                            "ts": result["answer"]["ts"], "channel": self.CHANNEL, "via": "reply"})
        closed = self.text_of(ask)
        self.assertNotIn(CODE, closed)  # the message is edited: outcome shown, code gone
        self.assertIn(self.OPERATOR, closed)

    def test_answer_accepts_label_case_and_code_without_dash(self):
        ask = self.ask()
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR2, "  DENY   7k3f9qxd ")
        result = self.poll()
        self.assertEqual((result["state"], result["answer"]["option_id"], result["answer"]["sender"]), ("answered", "deny", self.OPERATOR2))

    def test_seeded_red_sender_not_on_the_allowlist(self):
        ask = self.ask()
        self.fake.inject_reply(self.CHANNEL, ask, self.STRANGER, f"approve {CODE}")
        result = self.poll()
        self.assertEqual(result["state"], "pending")
        self.assertNotIn("answer", result)
        self.assertEqual(self.reasons(result), ["sender_not_allowed"])
        self.assertEqual(result["refused"][0]["sender"], self.STRANGER)
        # The same reply read under an allowlist that names the sender does count: the allowlist is the gate.
        self.store.data["ask/ask-1"]["seen"] = []
        allowed = self.poll(service=self.service(operators=[self.STRANGER]))
        self.assertEqual(allowed["state"], "answered")

    def test_seeded_red_wrong_code(self):
        ask = self.ask()
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, "approve 0000-0000")
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, "approve")
        result = self.poll()
        self.assertEqual(result["state"], "pending")
        self.assertEqual(self.reasons(result), ["wrong_code", "wrong_code"])
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, f"approve {CODE}")
        self.assertEqual(self.poll()["state"], "answered")

    def test_seeded_red_expired_code(self):
        ask = self.ask(ttl=600)
        self.clock.now += 601
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, f"approve {CODE}")
        result = self.poll()
        self.assertEqual(result["state"], "expired")
        self.assertNotIn("answer", result)
        self.assertNotIn(CODE, self.text_of(ask))
        calls = len(self.fake.calls)
        self.assertEqual(self.poll()["state"], "expired")  # stays expired; the provider is not even asked
        self.assertEqual(len(self.fake.calls), calls)
        # The same reply inside the window does count.
        self.clock.now -= 601
        ask2 = self.ask(ask_id="ask-2", code="AB12-CD34")
        self.fake.inject_reply(self.CHANNEL, ask2, self.OPERATOR, "approve AB12-CD34")
        self.assertEqual(self.poll("ask-2")["state"], "answered")

    def test_ask_already_expired_is_not_posted(self):
        out = invoke(self.service(), "channel.send", {"id": "m", "kind": "grant_ask", "title": "t", "ask": {"ask_id": "a", "code": CODE, "options": OPTIONS, "expires_at": self.clock() - 1}})
        self.assertEqual(out["error"]["code"], "expired")
        self.assertEqual(self.fake.calls, [])

    def test_seeded_red_replayed_approval_is_handed_over_once(self):
        ask = self.ask()
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, f"approve {CODE}")
        self.assertEqual(self.poll()["state"], "answered")
        again = self.poll()
        self.assertEqual(again["state"], "consumed")
        self.assertNotIn("answer", again)
        # The operator repeats the reply: still nothing.
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, f"approve {CODE}")
        self.assertNotIn("answer", self.poll())

    def test_seeded_red_a_code_backs_one_ask_only(self):
        first = self.ask()
        self.fake.inject_reply(self.CHANNEL, first, self.OPERATOR, f"approve {CODE}")
        self.assertEqual(self.poll()["state"], "answered")
        posts = len(self.fake.bot_posts())
        args = {"id": "m2", "kind": "grant_ask", "title": "t", "ask": {"ask_id": "ask-2", "code": CODE, "options": OPTIONS, "expires_at": self.clock() + 600}}
        out = invoke(self.service(), "channel.send", args)
        self.assertEqual(out["error"]["code"], "code_reused")
        self.assertEqual(len(self.fake.bot_posts()), posts)
        # A new ask with its own code is not answered by the old code.
        second = self.ask(ask_id="ask-2", code="ZX81-QL68")
        self.fake.inject_reply(self.CHANNEL, second, self.OPERATOR, f"approve {CODE}")
        result = self.poll("ask-2")
        self.assertEqual((result["state"], self.reasons(result)), ("pending", ["wrong_code"]))

    def test_seeded_red_a_message_that_answered_one_ask_cannot_answer_another(self):
        ask = self.ask()
        reply = self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, f"approve {CODE}")
        self.store.put(f"msg/{self.CHANNEL}/{reply}", "some-earlier-ask")
        result = self.poll()
        self.assertEqual((result["state"], self.reasons(result)), ("pending", ["replayed"]))

    def test_seeded_red_right_code_but_not_a_reply_to_the_ask(self):
        self.ask()
        other = self.ask(ask_id="ask-2", code="ZX81-QL68")
        self.fake.inject_message(self.CHANNEL, self.OPERATOR, f"approve {CODE}")       # top level
        self.fake.inject_reply(self.CHANNEL, other, self.OPERATOR, f"approve {CODE}")  # on another ask
        result = self.poll()
        self.assertEqual(result["state"], "pending")
        self.assertNotIn("answer", result)
        self.assertIn("not_a_reply", self.reasons(result))
        self.assertEqual(self.poll("ask-2")["state"], "pending")

    def test_free_text_never_answers_and_chatter_is_ignored(self):
        ask = self.ask()
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, "sure, go ahead")
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, f"please approve it, the code is {CODE} I think")
        self.fake.inject_message(self.CHANNEL, self.STRANGER, "lunch?")
        result = self.poll()
        self.assertEqual(result["state"], "pending")
        self.assertEqual(self.reasons(result), ["not_an_answer", "not_an_answer"])
        self.assertEqual(result["ignored"], 1)
        self.assertNotIn("go ahead", json.dumps(result))  # refusals never quote the message

    def test_a_refusal_is_reported_once(self):
        ask = self.ask()
        self.fake.inject_reply(self.CHANNEL, ask, self.STRANGER, f"approve {CODE}")
        self.assertEqual(len(self.poll()["refused"]), 1)
        self.assertEqual(self.poll()["refused"], [])

    def test_bot_messages_never_answer(self):
        ask = self.ask()
        provider = self.provider_cls(self.service()._provider()[0].client, self.fake.token, self.provider_cls.default_api)
        provider.post(self.CHANNEL, f"approve {CODE}", reply_to=ask)
        result = self.poll(service=self.service(operators=[self.OPERATOR, "UBOT00001", "900000000000000001"]))
        self.assertEqual((result["state"], result["refused"]), ("pending", []))

    def test_first_valid_answer_wins(self):
        ask = self.ask()
        self.fake.inject_reply(self.CHANNEL, ask, self.STRANGER, f"approve {CODE}")
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR2, f"deny {CODE}")
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, f"approve {CODE}")
        result = self.poll()
        self.assertEqual((result["answer"]["option_id"], result["answer"]["sender"]), ("deny", self.OPERATOR2))

    def test_allowlist_cannot_be_passed_in_a_call(self):
        ask = self.ask()
        self.fake.inject_reply(self.CHANNEL, ask, self.STRANGER, f"approve {CODE}")
        out = invoke(self.service(), "channel.poll", {"ask_id": "ask-1", "operators": [self.STRANGER]})
        self.assertEqual(out["error"]["code"], "bad_request")
        self.assertEqual(self.store.data["ask/ask-1"]["state"], "pending")

    def test_no_operators_means_no_ask_and_no_answer(self):
        args = {"id": "m", "kind": "grant_ask", "title": "t", "ask": {"ask_id": "ask-1", "code": CODE, "options": OPTIONS, "expires_at": self.clock() + 600}}
        out = invoke(self.service(operators=[]), "channel.send", args)
        self.assertEqual(out["error"]["code"], "no_operators")
        ask = self.ask()
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, f"approve {CODE}")
        result = self.poll(service=self.service(operators=[]))
        self.assertEqual((result["state"], self.reasons(result)), ("pending", ["sender_not_allowed"]))

    def test_unknown_ask_and_resent_ask(self):
        self.assertEqual(invoke(self.service(), "channel.poll", {"ask_id": "nope"})["error"]["code"], "unknown_ask")
        ask = self.ask()
        again = self.service().send({"id": "m", "kind": "grant_ask", "title": "t", "ask": {"ask_id": "ask-1", "code": CODE, "options": OPTIONS, "expires_at": self.clock() + 600}})
        self.assertEqual((again["duplicate"], again["channel_msg_id"]), (True, ask))
        self.assertEqual(len(self.fake.bot_posts()), 1)
        other = invoke(self.service(), "channel.send", {"id": "m", "kind": "grant_ask", "title": "t", "ask": {"ask_id": "ask-1", "code": "OTHER-999", "options": OPTIONS, "expires_at": self.clock() + 600}})
        self.assertEqual(other["error"]["code"], "ask_exists")

    def test_code_is_not_kept_in_the_store(self):
        self.ask()
        self.assertNotIn(CODE, json.dumps(self.store.data))
        self.assertNotIn(CODE.replace("-", ""), json.dumps(self.store.data))

    def test_store_failure_approves_nothing(self):
        ask = self.ask()
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, f"approve {CODE}")
        real_put = self.store.put
        self.store.put = mock.Mock(side_effect=OSError("store down"))
        with self.assertRaises(OSError):
            self.poll()
        self.store.put = real_put
        self.assertEqual(self.store.data["ask/ask-1"]["state"], "pending")

    def test_unknown_action(self):
        self.assertEqual(invoke(self.service(), "channel.listen", {})["error"]["code"], "unknown_action")

    # -- the real process, the real transport, a loopback fake --------------------------------

    def _exchange(self, proc, request, config, store, on_api=None):
        proc.stdin.write(json.dumps(request) + "\n")
        proc.stdin.flush()
        verbs = []
        while True:
            line = proc.stdout.readline()
            self.assertTrue(line, "the plugin closed its stdout")
            msg = json.loads(line)
            if "api" not in msg:
                return msg, verbs
            verbs.append(msg["api"])
            if on_api:
                on_api()
            verb, args = msg["api"], msg.get("args") or {}
            if verb == "config.get":
                value = config
            elif verb == "secrets.handle":
                value = {"handle": "secret://" + args["name"], "available": True}
            elif verb == "secrets.reveal":
                value = self.fake.token if args["handle"] == "secret://" + self.provider_cls.secret else None
            elif verb == "store.get":
                value = store.get(args["key"])
            elif verb == "store.put":
                store[args["key"]] = args["value"]
                value = None
            else:
                self.fail(f"unexpected api call {verb}")
            proc.stdin.write(json.dumps({"api_reply": msg["id"], "ok": True, "value": value}) + "\n")
            proc.stdin.flush()

    def test_stdio_plugin_end_to_end_holds_no_listening_socket(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("needs /proc")
        store, seen = {}, []
        with LoopbackServer(self.fake) as server:
            # The check itself can see a listener: this test process holds the fake's.
            self.assertTrue(listening_sockets(os.getpid()))
            config = dict(self.config, api_url=server.url)
            sdk = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": sdk, "PYTHONDONTWRITEBYTECODE": "1", "SLACK_BOT_TOKEN": "env-token-must-not-be-used", "DISCORD_BOT_TOKEN": "env-token-must-not-be-used"}
            proc = subprocess.Popen([sys.executable, self.main], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, env=env, cwd=os.path.dirname(self.main))
            try:
                check = lambda: seen.append(listening_sockets(proc.pid))  # noqa: E731
                import time
                expires = time.time() + 600
                send = {"v": 1, "id": "i1", "invoke": "channel.send", "args": {"id": "m1", "kind": "grant_ask", "title": "deploy", "body": f"key {FAKE_AWS}",
                        "ask": {"ask_id": "ask-1", "code": CODE, "options": OPTIONS, "expires_at": expires}}}
                reply, verbs = self._exchange(proc, send, config, store, check)
                self.assertEqual(reply["id"], "i1")
                self.assertTrue(reply["result"]["delivered"], reply)
                self.assertEqual(verbs[0], "config.get")
                self.assertIn("secrets.reveal", verbs)
                ask = reply["result"]["channel_msg_id"]
                self.fake.inject_reply(self.CHANNEL, ask, self.STRANGER, f"approve {CODE}")
                reply, _ = self._exchange(proc, {"v": 1, "id": "i2", "invoke": "channel.poll", "args": {"ask_id": "ask-1"}}, config, store, check)
                self.assertEqual((reply["result"]["state"], [r["reason"] for r in reply["result"]["refused"]]), ("pending", ["sender_not_allowed"]))
                self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, f"approve {CODE}")
                reply, _ = self._exchange(proc, {"v": 1, "id": "i3", "invoke": "channel.poll", "args": {"ask_id": "ask-1"}}, config, store, check)
                self.assertEqual((reply["result"]["state"], reply["result"]["answer"]["sender"]), ("answered", self.OPERATOR))
                reply, _ = self._exchange(proc, {"v": 1, "id": "i4", "invoke": "channel.poll", "args": {"ask_id": "ask-1"}}, config, store, check)
                self.assertEqual(reply["result"]["state"], "consumed")
                reply, _ = self._exchange(proc, {"v": 2, "id": "i5", "invoke": "channel.send", "args": {}}, config, store)
                self.assertEqual(reply["error"]["code"], "unsupported_version")
                reply, _ = self._exchange(proc, {"v": 1, "id": "i6", "event": "pre_tool", "input": {}}, config, store)
                self.assertEqual(reply, {"id": "i6"})
                check()
            finally:
                proc.stdin.close()
                proc.wait(timeout=10)
                err = proc.stderr.read()
                proc.stdout.close()
                proc.stderr.close()
        self.assertEqual(proc.returncode, 0, err)
        self.assertGreater(len(seen), 8)
        self.assertEqual([s for s in seen if s], [])
        self.assertNotIn(FAKE_AWS, self.fake.wire())
        self.assertNotIn("env-token", json.dumps([c["headers"] for c in self.fake.calls]))
