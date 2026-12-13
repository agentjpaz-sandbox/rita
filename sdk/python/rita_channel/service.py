"""`channel.send` and `channel.poll`, written once over a small Provider interface.

A Provider knows one chat service: how to post, edit and read back. Everything that decides
whether something is sent, or whether a reply counts, lives here and in `approval`.

What the service needs from the core, all injected:
  config    this plugin's profile section (a dict)
  secrets   .resolve(name) -> token value, at the point of use
  store     .get(key) -> value or None, .put(key, value)   (the plugin's own namespace)
  transport a transport.Transport
The service never reads the environment and never opens a listening socket.
"""
import time

from . import approval, redact
from .contract import (
    ChannelError,
    code_digest,
    code_registry_key,
    render,
    render_closed,
    same_digest,
    validate_poll,
    validate_send,
)
from .transport import Client, RateLimited, RetryPolicy, TransportError, check_url

SEEN_MAX = 500


class Provider:
    """One chat service. Subclasses set the class attributes and implement the four calls."""

    name = ""
    hosts = ()             # provider hosts a token may be sent to
    default_api = ""
    secret = ""            # default secret name for the bot token
    limit = 2000           # characters per message
    reactions = False

    def __init__(self, client, token, api_url):
        self.client, self.token, self.api_url = client, token, api_url.rstrip("/")

    def escape(self, text):
        """Make text inert in this service's markup (no pings, no injected links)."""
        return text

    def post(self, channel, text, reply_to=None):
        """Post; returns (message_id, ts)."""
        raise NotImplementedError

    def update(self, channel, message_id, text):
        raise NotImplementedError

    def read(self, channel, ask_message_id):
        """Everything since the ask: ([approval.Message], [approval.Reaction on the ask])."""
        raise NotImplementedError


def _operators(config):
    value = config.get("operators") or []
    if isinstance(value, dict):  # {channel user id: operator name}
        value = list(value)
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ChannelError("bad_config", "`operators` must be a list of channel user ids")
    return value


class Service:
    def __init__(self, provider_cls, config, secrets, store, transport, clock=time.time, sleep=time.sleep, policy=None):
        self.provider_cls, self.config = provider_cls, dict(config or {})
        self.secrets, self.store, self.transport = secrets, store, transport
        self.clock, self.sleep, self.policy = clock, sleep, policy or RetryPolicy()
        self.client = None

    # -- set-up -------------------------------------------------------------------------------

    def _channel(self, target):
        if target is None:
            channel = self.config.get("channel")
        else:
            named = self.config.get("channels") or {}
            if not isinstance(named, dict) or target not in named:
                raise ChannelError("unknown_target", "`target` must be a name under `channels` in the profile")
            channel = named[target]
        if not isinstance(channel, str) or not channel:
            raise ChannelError("bad_config", "set `channel` in this plugin's profile section")
        return channel

    def _provider(self):
        """Resolve the token and build the provider, at call time."""
        cls = self.provider_cls
        api_url = self.config.get("api_url") or cls.default_api
        try:
            check_url(api_url, cls.hosts)
        except TransportError as e:
            raise ChannelError("bad_config", f"api_url refused: {e}") from None
        name = self.config.get("token_secret") or cls.secret
        token = self.secrets.resolve(name)
        if not isinstance(token, str) or not token:
            raise ChannelError("no_token", f"the secret `{name}` is not set")
        self.client = Client(self.transport, self.policy, self.sleep)
        return cls(self.client, token, api_url), token

    @staticmethod
    def _failure(e):
        if isinstance(e, RateLimited):
            return ChannelError("rate_limited", "the provider asked us to wait", retry_after=e.retry_after)
        if isinstance(e, TransportError):
            return ChannelError("unreachable", "the provider could not be reached")
        return e

    # -- channel.send -------------------------------------------------------------------------

    def send(self, args):
        msg = validate_send(args)
        ask = msg["ask"]
        channel = self._channel(msg["target"])
        now = self.clock()
        record_key = None
        if ask:
            record_key = "ask/" + ask["ask_id"]
            digest = code_digest(ask["ask_id"], ask["code"])
            existing = self.store.get(record_key)
            if existing:
                if same_digest(existing.get("code_digest", ""), digest):  # the core retried the same send
                    return {"delivered": True, "duplicate": True, "channel": existing["channel"], "channel_msg_id": existing["channel_msg_id"]}
                raise ChannelError("ask_exists", "this ask_id was already sent with another code")
            if self.store.get(code_registry_key(ask["code"])) is not None:
                raise ChannelError("code_reused", "this code was issued before; a code backs one ask only")
            if ask["expires_at"] <= now:
                raise ChannelError("expired", "the ask is already past `expires_at`")
            if not _operators(self.config):
                raise ChannelError("no_operators", "no operator is allow-listed, so nobody could answer")
        provider, token = self._provider()

        # Redact every caller-supplied field, then refuse to send if a secret shape is still there.
        kinds = set()
        for key in ("title", "body", "action"):
            msg[key], found = redact.redact(msg[key], literals=(token,))
            kinds.update(found)
        leaks = sorted({k for key in ("title", "body", "action") for k in redact.findings(msg[key], literals=(token,))})
        if leaks:
            return {"delivered": False, "channel": channel, "error": {"code": "leak", "message": "not sent: " + ", ".join(leaks)}}
        escaped = dict(msg, **{key: provider.escape(msg[key]) for key in ("title", "body", "action")})
        text = render(escaped, provider.limit)
        result = {"delivered": False, "channel": channel}
        if kinds:
            result["redacted"] = sorted(kinds)

        dedupe_key = "dedupe/" + msg["dedupe_key"] if msg["dedupe_key"] and not ask else None
        try:
            earlier = self.store.get(dedupe_key) if dedupe_key else None
            window = float(self.config.get("dedupe_window_s", 3600))
            if earlier and earlier.get("channel") == channel and now - earlier.get("at", 0) <= window:
                try:
                    provider.update(channel, earlier["channel_msg_id"], text)
                    result.update(delivered=True, updated=True, channel_msg_id=earlier["channel_msg_id"])
                    return result
                except ChannelError:
                    pass  # the earlier message is gone; post a new one
            message_id, ts = provider.post(channel, text)
        except (ChannelError, RateLimited, TransportError) as e:
            result["error"] = self._failure(e).as_dict()
            return result
        if ask:
            self.store.put(code_registry_key(ask["code"]), ask["ask_id"])
            self.store.put(record_key, {
                "ask_id": ask["ask_id"], "state": "pending", "channel": channel, "channel_msg_id": message_id,
                "code_digest": digest, "options": ask["options"], "expires_at": ask["expires_at"],
                "posted_at": ts, "title": msg["title"], "seen": [],
            })
        elif dedupe_key:
            self.store.put(dedupe_key, {"channel": channel, "channel_msg_id": message_id, "at": now})
        result.update(delivered=True, channel_msg_id=message_id)
        return result

    # -- channel.poll -------------------------------------------------------------------------

    def poll(self, args):
        ask_id = validate_poll(args)["ask_id"]
        key = "ask/" + ask_id
        ask = self.store.get(key)
        if not ask:
            raise ChannelError("unknown_ask", "no ask with this id was sent through this channel")
        result = {"ask_id": ask_id, "state": ask["state"], "refused": [], "ignored": 0, "awaiting_option": 0}
        if ask["state"] == "answered":
            # The answer was handed over once. Asking again never yields a second approval.
            result["state"] = "consumed"
            return result
        if ask["state"] == "expired":
            return result
        operators = _operators(self.config)
        provider, _ = self._provider()
        if self.clock() >= ask["expires_at"]:
            ask["state"] = "expired"
            self.store.put(key, ask)
            self._close(provider, ask, "Expired with no answer.")
            result["state"] = "expired"
            return result
        try:
            messages, reactions = provider.read(ask["channel"], ask["channel_msg_id"])
        except (ChannelError, RateLimited, TransportError) as e:
            result["error"] = self._failure(e).as_dict()
            return result
        outcome = approval.evaluate(ask, messages, reactions, operators, lambda mid: self.store.get(self._used(ask, mid)) is not None)
        if self.clock() >= ask["expires_at"]:  # the read took us past the deadline
            outcome.answer = None
        result.update(refused=outcome.refused, ignored=outcome.ignored, awaiting_option=outcome.awaiting_option)
        ask["seen"] = (list(ask.get("seen") or []) + outcome.seen)[-SEEN_MAX:]
        if outcome.answer:
            answer = dict(outcome.answer, channel=ask["channel"])
            ask["state"], ask["answer"] = "answered", answer
            # Recorded before it is returned: if the write fails the call fails and nothing is approved.
            self.store.put(self._used(ask, answer["message_id"]), ask_id)
            self.store.put(key, ask)
            result.update(state="answered", answer=answer)
            label = next(o["label"] for o in ask["options"] if o["id"] == answer["option_id"])
            self._close(provider, ask, f"Answered: {label}, by {answer['sender']}.")
        elif outcome.seen:
            self.store.put(key, ask)
        return result

    @staticmethod
    def _used(ask, message_id):
        return f"msg/{ask['channel']}/{message_id}"

    def _close(self, provider, ask, how):
        """Edit the ask so it shows the outcome and no longer shows the code. Best effort."""
        try:
            provider.update(ask["channel"], ask["channel_msg_id"], render_closed(provider.escape(ask["title"]), how))
        except (ChannelError, RateLimited, TransportError):
            pass
