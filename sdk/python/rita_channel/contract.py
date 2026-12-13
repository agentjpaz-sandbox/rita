"""The channel contract: what `channel.send` and `channel.poll` take and return, and how a message
is worded. Both channels use this file unchanged; only escaping and transport differ.

channel.send  args    {id, kind, title, body?, severity?, action?, dedupe_key?, target?, ask?}
              ask     {ask_id, code, options: [{id, label}], expires_at}   (kind = "grant_ask" only)
              result  {delivered, channel, channel_msg_id?, updated?, duplicate?, redacted?, error?}

channel.poll  args    {ask_id}
              result  {ask_id, state, answer?, refused, ignored, awaiting_option, error?}
              state   pending | answered | consumed | expired
              answer  {option_id, sender, message_id, ts, channel, via}

`code` is made by the core or the console for one ask, shown in the channel message and nowhere
else. `expires_at` and every `ts` are Unix seconds. The operator allowlist is profile config; it is
never taken from the arguments of a call.
"""
import hashlib
import hmac
import re
import time

KINDS = {
    "grant_ask": "Grant request",
    "deny": "Denied",
    "gate_verdict": "Gate verdict",
    "alert": "On-call alert",
    "info": "Notice",
}
SEVERITIES = ("info", "warning", "error", "critical")
SEND_KEYS = {"id", "kind", "title", "body", "severity", "action", "dedupe_key", "target", "ask"}
ASK_KEYS = {"ask_id", "code", "options", "expires_at"}
POLL_KEYS = {"ask_id"}
ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")
CODE_MIN = 6
TRUNCATED = "\n… (cut; the full text is in the console)"


class ChannelError(Exception):
    """A refused call. `code` is stable and machine-read; `message` never holds a secret."""

    def __init__(self, code, message="", retry_after=None):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.retry_after = code, message, retry_after

    def as_dict(self):
        out = {"code": self.code, "message": self.message}
        if self.retry_after is not None:
            out["retry_after"] = self.retry_after
        return out


def _text(args, key, required=False, limit=20000):
    value = args.get(key)
    if value is None or value == "":
        if required:
            raise ChannelError("bad_request", f"`{key}` is required")
        return ""
    if not isinstance(value, str):
        raise ChannelError("bad_request", f"`{key}` must be a string")
    return value[:limit]


def _ident(value, key):
    if not isinstance(value, str) or not ID.match(value):
        raise ChannelError("bad_request", f"`{key}` must be 1-96 characters of letters, digits and . _ : -")
    return value


def normalize_code(code):
    """Codes compare without case, dashes or spaces: `7k3f-9qxd` is `7K3F9QXD`."""
    return re.sub(r"[\s-]", "", str(code)).upper()


def code_digest(ask_id, code):
    """What the plugin keeps instead of the code. Bound to the ask it was made for."""
    return hashlib.sha256(f"{ask_id}\0{normalize_code(code)}".encode()).hexdigest()


def code_registry_key(code):
    return "code/" + hashlib.sha256(normalize_code(code).encode()).hexdigest()


def same_digest(a, b):
    return hmac.compare_digest(str(a), str(b))


def validate_send(args):
    """Check `channel.send` arguments; returns a normalised copy. Unknown keys are errors, so an
    `operators` or `token` argument cannot ride along."""
    if not isinstance(args, dict):
        raise ChannelError("bad_request", "args must be an object")
    unknown = sorted(set(args) - SEND_KEYS)
    if unknown:
        raise ChannelError("bad_request", f"unknown argument `{unknown[0]}`")
    kind = args.get("kind")
    if kind not in KINDS:
        raise ChannelError("bad_request", f"`kind` must be one of {', '.join(KINDS)}")
    severity = args.get("severity") or "info"
    if severity not in SEVERITIES:
        raise ChannelError("bad_request", f"`severity` must be one of {', '.join(SEVERITIES)}")
    out = {
        "id": _ident(args.get("id"), "id"),
        "kind": kind,
        "severity": severity,
        "title": _text(args, "title", required=True, limit=300),
        "body": _text(args, "body"),
        "action": _text(args, "action", limit=500),
        "dedupe_key": _ident(args["dedupe_key"], "dedupe_key") if args.get("dedupe_key") else None,
        "target": _ident(args["target"], "target") if args.get("target") else None,
        "ask": None,
    }
    ask = args.get("ask")
    if kind == "grant_ask":
        if not isinstance(ask, dict):
            raise ChannelError("bad_request", "a grant_ask needs `ask`")
        unknown = sorted(set(ask) - ASK_KEYS)
        if unknown:
            raise ChannelError("bad_request", f"unknown argument `ask.{unknown[0]}`")
        code = ask.get("code")
        if not isinstance(code, str) or not re.fullmatch(r"[A-Z0-9]+", normalize_code(code)) or len(normalize_code(code)) < CODE_MIN:
            raise ChannelError("bad_request", f"`ask.code` must be at least {CODE_MIN} letters or digits")
        options = ask.get("options")
        if not isinstance(options, list) or not 1 <= len(options) <= 9:
            raise ChannelError("bad_request", "`ask.options` must list 1 to 9 options")
        seen, clean = set(), []
        for option in options:
            if not isinstance(option, dict):
                raise ChannelError("bad_request", "each option is {id, label}")
            oid = _ident(option.get("id"), "ask.options[].id")
            label = option.get("label") or oid
            if not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,39}", label):
                raise ChannelError("bad_request", "an option label is 1-40 letters, digits, spaces, _ or -")
            names = {oid.casefold(), " ".join(label.casefold().split())}
            if names & seen:
                raise ChannelError("bad_request", "two options share a name")
            seen |= names
            clean.append({"id": oid, "label": label})
        expires_at = ask.get("expires_at")
        if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
            raise ChannelError("bad_request", "`ask.expires_at` must be Unix seconds")
        out["ask"] = {"ask_id": _ident(ask.get("ask_id"), "ask.ask_id"), "code": code.strip(), "options": clean, "expires_at": float(expires_at)}
    elif ask is not None:
        raise ChannelError("bad_request", "only a grant_ask carries `ask`")
    return out


def validate_poll(args):
    if not isinstance(args, dict):
        raise ChannelError("bad_request", "args must be an object")
    unknown = sorted(set(args) - POLL_KEYS)
    if unknown:
        raise ChannelError("bad_request", f"unknown argument `{unknown[0]}`")
    return {"ask_id": _ident(args.get("ask_id"), "ask_id")}


def _utc(ts):
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts))


def head(msg):
    sev = "" if msg["severity"] == "info" else f"[{msg['severity']}] "
    return f"{sev}{KINDS[msg['kind']]}: {msg['title']}"


def render(msg, limit):
    """The text of an outgoing message, at most `limit` characters. `msg` is already redacted.

    The body is what gets cut when the text is too long: the heading, and for an ask the options,
    the code and the instructions, always survive.
    """
    top = head(msg)
    tail = []
    if msg["action"]:
        tail.append(f"Action: {msg['action']}")
    ask = msg["ask"]
    if ask:
        labels = " | ".join(o["label"] for o in ask["options"])
        first = ask["options"][0]["label"]
        tail += [
            f"Options: {labels}",
            f"To answer, reply to this message with an option and the code, for example: {first} {ask['code']}",
            f"Code: {ask['code']} (one use; expires {_utc(ask['expires_at'])})",
            "Only an allow-listed operator's reply counts.",
        ]
    fixed = len(top) + sum(len(t) + 1 for t in tail) + 1
    body = msg["body"]
    room = max(0, limit - fixed)
    if len(body) > room:
        body = body[: max(0, room - len(TRUNCATED))].rstrip() + TRUNCATED if room > len(TRUNCATED) else ""
    return "\n".join([top] + ([body] if body else []) + tail)[:limit]


def render_closed(title, how):
    """What an ask's message is edited to once it is answered or expired. Carries no code."""
    return f"{KINDS['grant_ask']}: {title}\n{how}"
