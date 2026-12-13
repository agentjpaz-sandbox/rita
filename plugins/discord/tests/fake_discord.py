"""A fake Discord REST API, in the test process. No request leaves the machine."""
import re

from rita_channel.testing import FakeApi, json_response

BOT_USER = "900000000000000001"
EPOCH_MS = 1420070400000


class FakeDiscord(FakeApi):
    def __init__(self, token="fake-discord-bot-token"):
        super().__init__(token)
        self.messages = {}  # channel -> [message dict], oldest first
        self.n = 0

    # -- test controls ------------------------------------------------------------------------

    def _id(self):
        self.n += 1
        return str(((1_800_000_000_000 + self.n * 1000 - EPOCH_MS) << 22) | self.n)

    def _add(self, channel, user, text, reply_to=None, bot=False):
        m = {"id": self._id(), "type": 19 if reply_to else 0, "channel_id": channel, "content": text, "author": {"id": user, "bot": bot}}
        if reply_to:
            m["message_reference"] = {"message_id": reply_to, "channel_id": channel}
        self.messages.setdefault(channel, []).append(m)
        return m["id"]

    def inject_reply(self, channel, ask_id, user, text):
        return self._add(channel, user, text, reply_to=ask_id)

    def inject_message(self, channel, user, text):
        return self._add(channel, user, text)

    def bot_posts(self):
        return [{"channel": c, "id": m["id"], "text": m["content"]} for c, ms in self.messages.items() for m in ms if m["author"]["bot"]]

    # -- the API ------------------------------------------------------------------------------

    def route(self, method, path, query, payload, headers):
        if headers.get("authorization") != f"Bot {self.token}":
            return json_response(401, {"message": "401: Unauthorized", "code": 0})
        m = re.fullmatch(r".*/channels/(\d+)/messages(?:/(\d+))?", path)
        if not m:
            return json_response(404, {"message": "404: Not Found", "code": 0})
        channel, message_id = m.groups()
        if method == "POST" and not message_id:
            new = self._add(channel, BOT_USER, payload.get("content", ""), reply_to=(payload.get("message_reference") or {}).get("message_id"), bot=True)
            return json_response(200, {"id": new, "channel_id": channel, "content": payload.get("content", "")})
        if method == "PATCH" and message_id:
            for msg in self.messages.get(channel, []):
                if msg["id"] == message_id:
                    msg["content"] = payload.get("content", "")
                    return json_response(200, msg)
            return json_response(404, {"message": "Unknown Message", "code": 10008})
        if method == "GET" and not message_id:
            after, limit = int(query.get("after", 0)), int(query.get("limit", 50))
            later = [msg for msg in self.messages.get(channel, []) if int(msg["id"]) > after][:limit]
            return json_response(200, list(reversed(later)))  # Discord answers newest first
        return json_response(405, {"message": "405: Method Not Allowed", "code": 0})
