"""Discord as a rita channel: channel messages through the bot REST API, replies found by polling.

Outbound HTTPS only. There is no gateway websocket, no interactions endpoint and no webhook
receiver: an operator answers with Discord's Reply on the ask, and `channel.poll` reads the
channel's messages after the ask.

The bot needs View Channel, Send Messages and Read Message History in the channel, and the Message
Content intent to see reply text in a server channel (a DM with the bot does not need it).
"""
import json
import re
import urllib.parse

from rita_channel.approval import Message
from rita_channel.contract import ChannelError
from rita_channel.service import Provider

SNOWFLAKE = re.compile(r"^[0-9]{5,20}$")
EPOCH_MS = 1420070400000
PAGES = 5
REPLY = 19  # message type: a reply
STATUS = {401: ("invalid_auth", "the bot token was refused"), 403: ("missing_access", "the bot lacks permission in that channel"), 404: ("not_found", "no such channel or message")}


def snowflake_ts(value):
    return ((int(value) >> 22) + EPOCH_MS) / 1000.0


class Discord(Provider):
    name = "discord"
    hosts = ("discord.com",)
    default_api = "https://discord.com/api/v10"
    secret = "discord:bot"
    limit = 2000

    def _call(self, method, path, payload=None, query=None):
        headers = {"Authorization": f"Bot {self.token}", "User-Agent": "DiscordBot (rita-channel, 0.1.0)"}
        url = self.api_url + path + ("?" + urllib.parse.urlencode(query) if query else "")
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode()
        # A PATCH with the same content is safe to repeat; a POST would post twice.
        response = self.client.request(method, url, headers, body, idempotent=method != "POST")
        if response.status >= 300:
            code, hint = STATUS.get(response.status, (f"http_{response.status}", "Discord refused the call"))
            raise ChannelError(code, hint)
        return response.json()

    @staticmethod
    def _id(value, what):
        if not SNOWFLAKE.match(str(value or "")):
            raise ChannelError("bad_config" if what == "channel" else "bad_response", f"a Discord {what} id is a number")
        return str(value)

    def _content(self, text):
        # No mention in the text pings anyone, and links do not unfurl (flag 4: suppress embeds).
        return {"content": text, "allowed_mentions": {"parse": []}, "flags": 4}

    def post(self, channel, text, reply_to=None):
        payload = self._content(text)
        if reply_to:
            payload["message_reference"] = {"message_id": reply_to}
        body = self._call("POST", f"/channels/{self._id(channel, 'channel')}/messages", payload)
        message_id = self._id(body.get("id") if isinstance(body, dict) else None, "message")
        return message_id, snowflake_ts(message_id)

    def update(self, channel, message_id, text):
        self._call("PATCH", f"/channels/{self._id(channel, 'channel')}/messages/{self._id(message_id, 'message')}", self._content(text))

    def read(self, channel, ask_message_id):
        out, after = [], self._id(ask_message_id, "message")
        for _ in range(PAGES):
            page = self._call("GET", f"/channels/{self._id(channel, 'channel')}/messages", query={"after": after, "limit": 100})
            page = [m for m in page if isinstance(m, dict) and SNOWFLAKE.match(str(m.get("id", "")))] if isinstance(page, list) else []
            for m in page:
                author = m.get("author") or {}
                ref = (m.get("message_reference") or {}).get("message_id") if m.get("type") == REPLY else None
                out.append(Message(m["id"], author.get("id"), m.get("content"), snowflake_ts(m["id"]), ref, bool(author.get("bot")) or bool(m.get("webhook_id"))))
            if len(page) < 100:
                break
            after = str(max(int(m["id"]) for m in page))
        return out, []
