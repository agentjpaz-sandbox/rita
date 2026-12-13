"""A fake Slack Web API, in the test process. No request leaves the machine."""
from rita_channel.testing import FakeApi, json_response

BOT_USER = "UBOT00001"


class FakeSlack(FakeApi):
    def __init__(self, token="xoxb-test-000-fake"):
        super().__init__(token)
        self.messages = {}     # channel -> [message dict]
        self.reactions = {}    # (channel, ts) -> {name: [users]}
        self.n = 0
        self.page_size = 200
        self.missing_scope = {}  # method -> needed scope

    # -- test controls ------------------------------------------------------------------------

    def _ts(self):
        self.n += 1
        return f"1800000000.{self.n:06d}"

    def _add(self, channel, user, text, thread_ts=None, bot=False):
        m = {"type": "message", "ts": self._ts(), "user": user, "text": text}
        if thread_ts:
            m["thread_ts"] = thread_ts
        if bot:
            m["bot_id"] = "B0001"
        self.messages.setdefault(channel, []).append(m)
        return m["ts"]

    def inject_reply(self, channel, ask_id, user, text):
        return self._add(channel, user, text, thread_ts=ask_id)

    def inject_message(self, channel, user, text):
        return self._add(channel, user, text)

    def inject_reaction(self, channel, message_id, user, name):
        self.reactions.setdefault((channel, message_id), {}).setdefault(name, []).append(user)

    def bot_posts(self):
        return [{"channel": c, "id": m["ts"], "text": m["text"]} for c, ms in self.messages.items() for m in ms if m.get("bot_id")]

    # -- the API ------------------------------------------------------------------------------

    def route(self, method, path, query, payload, headers):
        if headers.get("authorization") != f"Bearer {self.token}":
            return json_response(200, {"ok": False, "error": "invalid_auth"})
        name = path.rsplit("/", 1)[-1]
        args = payload if method == "POST" else query
        if name in self.missing_scope:
            return json_response(200, {"ok": False, "error": "missing_scope", "needed": self.missing_scope[name]})
        channel = args.get("channel")
        if name == "chat.postMessage":
            ts = self._add(channel, BOT_USER, args.get("text", ""), thread_ts=args.get("thread_ts"), bot=True)
            return json_response(200, {"ok": True, "channel": channel, "ts": ts})
        if name == "chat.update":
            for m in self.messages.get(channel, []):
                if m["ts"] == args.get("ts"):
                    m["text"] = args.get("text", "")
                    return json_response(200, {"ok": True, "channel": channel, "ts": m["ts"]})
            return json_response(200, {"ok": False, "error": "message_not_found"})
        if name in ("conversations.replies", "conversations.history"):
            ms = self.messages.get(channel, [])
            if name == "conversations.replies":
                ms = [m for m in ms if m["ts"] == args.get("ts") or m.get("thread_ts") == args.get("ts")]
            else:
                ms = [m for m in ms if float(m["ts"]) >= float(args.get("oldest", 0)) and not m.get("thread_ts")]
            start = int(args.get("cursor") or 0)
            page = ms[start:start + self.page_size]
            more = start + self.page_size < len(ms)
            return json_response(200, {"ok": True, "messages": page, "has_more": more, "response_metadata": {"next_cursor": str(start + self.page_size) if more else ""}})
        if name == "reactions.get":
            rs = self.reactions.get((channel, args.get("timestamp")), {})
            return json_response(200, {"ok": True, "message": {"reactions": [{"name": n, "users": u, "count": len(u)} for n, u in rs.items()]}})
        return json_response(200, {"ok": False, "error": "unknown_method"})
