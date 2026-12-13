"""Slack as a rita channel: `chat.postMessage` out, `conversations.replies` polled for answers.

Outbound HTTPS only. There is no Events API endpoint, no Socket Mode connection and no incoming
webhook receiver: an operator's reply is found by asking Slack for the ask's thread.

Scopes the bot token needs: `chat:write`; `channels:history` (or `groups:history`, `im:history`)
to read replies; `reactions:read` only if operators answer with a reaction.
"""
import json
import re
import urllib.parse

from rita_channel.approval import Message, Reaction
from rita_channel.contract import ChannelError
from rita_channel.service import Provider

CHANNEL_ID = re.compile(r"^[CGD][A-Z0-9]{2,20}$")
TS = re.compile(r"^[0-9]{1,12}\.[0-9]{1,9}$")
PAGES = 5
HINTS = {
    "not_in_channel": "invite the bot to the channel",
    "channel_not_found": "check `channel` in the profile; it must be a channel id the bot can see",
    "invalid_auth": "the bot token was refused",
    "missing_scope": "the bot token lacks a scope",
}


class Slack(Provider):
    name = "slack"
    hosts = ("slack.com",)
    default_api = "https://slack.com/api"
    secret = "slack:bot"
    limit = 3000
    reactions = True

    def escape(self, text):
        # Slack reads <...> as links and mentions (<!channel>, <@U123>); as entities they are inert.
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def _call(self, method, params, write=False):
        if not CHANNEL_ID.match(str(params.get("channel", ""))):
            raise ChannelError("bad_config", "a Slack channel is an id such as C0123ABCD, not a name")
        headers = {"Authorization": f"Bearer {self.token}"}
        url = f"{self.api_url}/{method}"
        if write:
            headers["Content-Type"] = "application/json; charset=utf-8"
            response = self.client.request("POST", url, headers, json.dumps(params).encode(), idempotent=False)
        else:
            response = self.client.request("GET", url + "?" + urllib.parse.urlencode(params), headers)
        body = response.json()
        if response.status != 200 or not isinstance(body, dict):
            raise ChannelError(f"http_{response.status}", f"{method} failed")
        if not body.get("ok"):
            code = re.sub(r"[^a-z0-9_]", "", str(body.get("error", "unknown")).lower())[:40] or "unknown"
            hint = HINTS.get(code, "Slack refused the call")
            if code == "missing_scope" and isinstance(body.get("needed"), str):
                hint += " (" + re.sub(r"[^a-z:,._-]", "", body["needed"])[:80] + ")"
            raise ChannelError(code, f"{method}: {hint}")
        return body

    def post(self, channel, text, reply_to=None):
        params = {"channel": channel, "text": text, "unfurl_links": False, "unfurl_media": False}
        if reply_to:
            params["thread_ts"] = reply_to
        body = self._call("chat.postMessage", params, write=True)
        ts = str(body.get("ts", ""))
        if not TS.match(ts):
            raise ChannelError("bad_response", "chat.postMessage returned no message ts")
        return ts, float(ts)

    def update(self, channel, message_id, text):
        self._call("chat.update", {"channel": channel, "ts": message_id, "text": text}, write=True)

    def _pages(self, method, params, key="messages"):
        out, cursor = [], None
        for _ in range(PAGES):
            body = self._call(method, dict(params, limit=200, **({"cursor": cursor} if cursor else {})))
            out += [m for m in body.get(key) or [] if isinstance(m, dict)]
            cursor = (body.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        return out

    def read(self, channel, ask_message_id):
        found = {}

        def add(m, reply_to):
            ts = str(m.get("ts", ""))
            if not TS.match(ts) or m.get("subtype") not in (None, "thread_broadcast", "bot_message"):
                return
            is_bot = bool(m.get("bot_id")) or m.get("subtype") == "bot_message"
            found.setdefault(ts, Message(ts, m.get("user"), m.get("text"), float(ts), reply_to, is_bot))

        # Thread replies: the only messages that can answer the ask.
        for m in self._pages("conversations.replies", {"channel": channel, "ts": ask_message_id}):
            if m.get("thread_ts") == ask_message_id and m.get("ts") != ask_message_id:
                add(m, ask_message_id)
        # Top-level messages since the ask: read only so a misplaced answer can be refused by name.
        try:
            for m in self._pages("conversations.history", {"channel": channel, "oldest": ask_message_id}):
                if m.get("thread_ts") in (None, m.get("ts")):
                    add(m, None)
        except ChannelError:
            pass
        reactions = []
        try:
            body = self._call("reactions.get", {"channel": channel, "timestamp": ask_message_id, "full": "true"})
            for r in (body.get("message") or {}).get("reactions") or []:
                reactions += [Reaction(user, r.get("name")) for user in r.get("users") or []]
        except ChannelError:
            pass  # no reactions:read scope: replies still work
        return list(found.values()), reactions
