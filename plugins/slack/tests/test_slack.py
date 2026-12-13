"""Slack channel tests. Every request goes to FakeSlack in this process; no real Slack call is made."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
sys.path[:0] = [HERE, PLUGIN, os.path.join(PLUGIN, "..", "..", "sdk", "python")]

from fake_slack import FakeSlack  # noqa: E402
from rita_channel.conformance import CODE, ChannelConformance, ChannelHarness  # noqa: E402
from rita_channel.shim import invoke  # noqa: E402
from slack_channel import Slack  # noqa: E402


class SlackConformance(ChannelConformance, unittest.TestCase):
    provider_cls, fake_cls, main = Slack, FakeSlack, os.path.join(PLUGIN, "main.py")
    CHANNEL, OPERATOR, OPERATOR2, STRANGER = "C0123ABCD", "U0OPER001", "U0OPER002", "U0STRANGE"


class SlackOnly(ChannelHarness, unittest.TestCase):
    provider_cls, fake_cls, main = Slack, FakeSlack, os.path.join(PLUGIN, "main.py")
    CHANNEL, OPERATOR, OPERATOR2, STRANGER = "C0123ABCD", "U0OPER001", "U0OPER002", "U0STRANGE"

    def test_uses_the_documented_methods_and_never_a_webhook(self):
        ask = self.ask()
        self.poll()
        self.assertEqual(sorted(set(self.fake.paths())), ["/api/chat.postMessage", "/api/conversations.history", "/api/conversations.replies", "/api/reactions.get"])
        post = self.fake.calls[0]
        self.assertEqual((post["method"], post["json"]["channel"], post["json"]["unfurl_links"]), ("POST", self.CHANNEL, False))
        replies = next(c for c in self.fake.calls if c["path"].endswith("conversations.replies"))
        self.assertEqual((replies["method"], replies["query"]["ts"]), ("GET", ask))

    def test_mentions_and_links_are_made_inert(self):
        result = self.notice(title="<!channel> look", body="see <https://example.org|the console> & <@U0OPER001>")
        text = self.text_of(result["channel_msg_id"])
        self.assertNotIn("<", text)
        self.assertIn("&lt;!channel&gt;", text)
        self.assertIn("&amp;", text)

    def test_reaction_selects_the_option_when_the_reply_carries_the_code(self):
        ask = self.ask()
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, CODE)
        waiting = self.poll()
        self.assertEqual((waiting["state"], waiting["awaiting_option"], waiting["refused"]), ("pending", 1, []))
        self.fake.inject_reaction(self.CHANNEL, ask, self.OPERATOR, "white_check_mark")
        result = self.poll()
        self.assertEqual((result["state"], result["answer"]["option_id"], result["answer"]["via"]), ("answered", "approve", "reaction"))

    def test_numbered_reaction_selects_by_position(self):
        ask = self.ask()
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, CODE)
        self.fake.inject_reaction(self.CHANNEL, ask, self.OPERATOR, "two")
        self.assertEqual(self.poll()["answer"]["option_id"], "deny")

    def test_seeded_red_reaction_alone_never_approves(self):
        ask = self.ask()
        self.fake.inject_reaction(self.CHANNEL, ask, self.OPERATOR, "white_check_mark")
        result = self.poll()
        self.assertEqual((result["state"], self.reasons(result)), ("pending", ["reaction_without_code"]))
        self.assertEqual(self.poll()["refused"], [])  # reported once

    def test_seeded_red_reaction_from_a_stranger_or_for_another_operators_code(self):
        ask = self.ask()
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, CODE)       # the operator's code...
        self.fake.inject_reaction(self.CHANNEL, ask, self.STRANGER, "white_check_mark")  # ...a stranger's tick
        self.fake.inject_reaction(self.CHANNEL, ask, self.OPERATOR2, "white_check_mark")  # ...another operator's tick
        result = self.poll()
        self.assertEqual(result["state"], "pending")
        self.assertEqual(sorted(self.reasons(result)), ["reaction_without_code", "sender_not_allowed"])

    def test_seeded_red_two_different_reactions_are_ambiguous(self):
        ask = self.ask()
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, CODE)
        self.fake.inject_reaction(self.CHANNEL, ask, self.OPERATOR, "white_check_mark")
        self.fake.inject_reaction(self.CHANNEL, ask, self.OPERATOR, "x")
        result = self.poll()
        self.assertEqual((result["state"], self.reasons(result)), ("pending", ["ambiguous_reaction"]))

    def test_replies_are_read_across_pages(self):
        ask = self.ask()
        self.fake.page_size = 2
        for i in range(5):
            self.fake.inject_reply(self.CHANNEL, ask, self.STRANGER, f"note {i}")
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, f"approve {CODE}")
        result = self.poll()
        self.assertEqual(result["state"], "answered")
        self.assertEqual(len(result["refused"]), 5)

    def test_missing_scope_names_the_scope(self):
        self.fake.missing_scope["chat.postMessage"] = "chat:write"
        result = self.notice()
        self.assertEqual(result["error"]["code"], "missing_scope")
        self.assertIn("chat:write", result["error"]["message"])

    def test_no_reactions_scope_still_reads_replies(self):
        ask = self.ask()
        self.fake.missing_scope["reactions.get"] = "reactions:read"
        self.fake.missing_scope["conversations.history"] = "channels:history"
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, f"approve {CODE}")
        self.assertEqual(self.poll()["state"], "answered")

    def test_channel_must_be_an_id(self):
        result = self.notice(service=self.service(channel="#general"))
        self.assertEqual(result["error"]["code"], "bad_config")
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(invoke(self.service(), "channel.send", {"id": "n", "kind": "info", "title": "t", "target": "ops"})["error"]["code"], "unknown_target")
        named = self.service(channels={"ops": "C0999ZZZZ"}).send({"id": "n", "kind": "info", "title": "t", "target": "ops"})
        self.assertEqual(named["channel"], "C0999ZZZZ")


if __name__ == "__main__":
    unittest.main()
