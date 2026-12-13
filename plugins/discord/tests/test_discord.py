"""Discord channel tests. Every request goes to FakeDiscord in this process; no real Discord call is made."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
sys.path[:0] = [HERE, PLUGIN, os.path.join(PLUGIN, "..", "..", "sdk", "python")]

from discord_channel import Discord, snowflake_ts  # noqa: E402
from fake_discord import FakeDiscord  # noqa: E402
from rita_channel.conformance import CODE, ChannelConformance, ChannelHarness  # noqa: E402
from rita_channel.testing import json_response  # noqa: E402

IDS = dict(CHANNEL="700000000000000001", OPERATOR="800000000000000001", OPERATOR2="800000000000000002", STRANGER="800000000000000099")


class DiscordConformance(ChannelConformance, unittest.TestCase):
    provider_cls, fake_cls, main = Discord, FakeDiscord, os.path.join(PLUGIN, "main.py")
    locals().update(IDS)


class DiscordOnly(ChannelHarness, unittest.TestCase):
    provider_cls, fake_cls, main = Discord, FakeDiscord, os.path.join(PLUGIN, "main.py")
    locals().update(IDS)

    def test_uses_bot_rest_calls_and_never_a_webhook_or_gateway(self):
        ask = self.ask()
        self.poll()
        self.assertEqual(sorted(set(self.fake.paths())), [f"/api/v10/channels/{self.CHANNEL}/messages"])
        post, get = self.fake.calls[0], self.fake.calls[-1]
        self.assertEqual(post["method"], "POST")
        self.assertTrue(post["headers"]["authorization"].startswith("Bot "))
        self.assertTrue(post["headers"]["user-agent"].startswith("DiscordBot ("))
        self.assertEqual((get["method"], get["query"]["after"]), ("GET", ask))
        self.assertNotIn("webhooks", self.fake.wire())
        self.assertNotIn("gateway", self.fake.wire())

    def test_mentions_ping_nobody(self):
        self.notice(title="@everyone look", body="<@800000000000000001>")
        self.assertEqual(self.fake.calls[0]["json"]["allowed_mentions"], {"parse": []})

    def test_rate_limit_reads_fractional_retry_after_from_the_body(self):
        self.fake.script(json_response(429, {"message": "You are being rate limited.", "retry_after": 0.75, "global": False}))
        self.assertTrue(self.notice()["delivered"])
        self.assertEqual(self.clock.sleeps, [0.75])

    def test_rate_limit_falls_back_to_the_reset_after_header(self):
        self.fake.script(json_response(429, {}, {"X-RateLimit-Reset-After": "1.5"}))
        self.assertTrue(self.notice()["delivered"])
        self.assertEqual(self.clock.sleeps, [1.5])

    def test_seeded_red_plain_message_quoting_the_ask_is_not_a_reply(self):
        ask = self.ask()
        # A message that names the ask in a reference but is not of the reply type.
        mid = self.fake.inject_message(self.CHANNEL, self.OPERATOR, f"approve {CODE}")
        self.fake.messages[self.CHANNEL][-1]["message_reference"] = {"message_id": ask}
        result = self.poll()
        self.assertEqual((result["state"], result["refused"]), ("pending", [{"message_id": mid, "sender": self.OPERATOR, "reason": "not_a_reply"}]))

    def test_replies_are_read_across_pages(self):
        ask = self.ask()
        for i in range(120):
            self.fake.inject_message(self.CHANNEL, self.STRANGER, f"chatter {i}")
        self.fake.inject_reply(self.CHANNEL, ask, self.OPERATOR, f"approve {CODE}")
        result = self.poll()
        self.assertEqual((result["state"], result["ignored"]), ("answered", 120))

    def test_forbidden_and_missing_channel(self):
        self.fake.script(json_response(403, {"message": "Missing Access", "code": 50001}))
        self.assertEqual(self.notice()["error"]["code"], "missing_access")
        result = self.notice(service=self.service(channel="general"))
        self.assertEqual(result["error"]["code"], "bad_config")

    def test_snowflake_time(self):
        self.assertEqual(snowflake_ts("175928847299117063"), 1462015105.796)


if __name__ == "__main__":
    unittest.main()
