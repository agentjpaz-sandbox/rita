"""Does a channel message answer an ask? One rule, used by every channel.

An answer counts only when all of these hold:
  1. the sender id is in the operator allowlist from the profile;
  2. the message is a reply to the ask's own message (thread reply, or a reply reference);
  3. it carries the one-time code the ask displayed, for this ask;
  4. it names exactly one option (in the text, or as that operator's reaction on the ask);
  5. the ask is still pending and not expired, and the message was not used before.
Anything else is refused with a reason, or ignored when it is plainly unrelated chatter.
Refusals never quote the message text.
"""
from .contract import code_digest, normalize_code, same_digest

# Reaction names (Slack short names) that select an option by position, and the two common words.
NUMBERS = ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
WORDS = {
    "approve": ("white_check_mark", "heavy_check_mark", "+1", "thumbsup"),
    "deny": ("x", "no_entry", "-1", "thumbsdown"),
}


class Message:
    """One message read back from the provider."""

    def __init__(self, message_id, sender, text, ts, reply_to=None, is_bot=False):
        self.message_id, self.sender, self.text = str(message_id), str(sender or ""), text or ""
        self.ts, self.reply_to, self.is_bot = float(ts), (str(reply_to) if reply_to else None), bool(is_bot)


class Reaction:
    """One operator's reaction on the ask's own message."""

    def __init__(self, sender, name):
        self.sender, self.name = str(sender or ""), str(name or "").split(":")[0]


def reaction_option(name, options):
    """The option id a reaction selects, or None."""
    if name in NUMBERS and NUMBERS.index(name) < len(options):
        return options[NUMBERS.index(name)]["id"]
    for option in options:
        if name in WORDS.get(option["id"].casefold(), ()):
            return option["id"]
    return None


def _words(text):
    return " ".join(text.replace("`", " ").replace("*", " ").split())


def parse(text, options):
    """(option_id or None, code or None) from a reply's text.

    Accepted: `<option> <code>`, where the option is an id or a label, or the code alone (the option
    then comes from a reaction). Anything else is free text and answers nothing.
    """
    words = _words(text)
    if not words:
        return None, None
    names = {}
    for option in options:
        names[option["id"].casefold()] = option["id"]
        names[" ".join(option["label"].casefold().split())] = option["id"]
    if " " not in words:
        return None, words
    name, code = words.rsplit(" ", 1)
    if name.casefold() in names:
        return names[name.casefold()], code
    return None, None


def mentions_code(text, ask):
    return any(same_digest(code_digest(ask["ask_id"], w), ask["code_digest"]) for w in _words(text).split(" ") if w)


class Outcome:
    def __init__(self):
        self.answer = None        # {option_id, sender, message_id, ts, via}
        self.refused = []         # [{message_id?, sender, reason}]
        self.ignored = 0          # unrelated messages
        self.awaiting_option = 0  # a valid code with no option yet
        self.seen = []            # keys to remember so a refusal is reported once


def evaluate(ask, messages, reactions, operators, used_message):
    """Apply the rule to everything read back since the ask was posted.

    `ask` is the stored record (never the code itself, only its digest). `used_message(id)` says
    whether a message already answered some ask. The oldest valid answer wins.
    """
    out = Outcome()
    operators = {str(o) for o in operators}
    already = set(ask.get("seen") or [])
    options = ask["options"]
    picked = {}
    for r in reactions:
        option = reaction_option(r.name, options)
        if option is None:
            continue
        key = f"reaction:{r.sender}:{option}"
        if r.sender not in operators:
            if key not in already:
                out.refused.append({"sender": r.sender, "reason": "sender_not_allowed"})
                out.seen.append(key)
            continue
        picked.setdefault(r.sender, set()).add(option)
    coded = set()

    def refuse(m, reason):
        out.refused.append({"message_id": m.message_id, "sender": m.sender, "reason": reason})
        out.seen.append(m.message_id)

    for m in sorted(messages, key=lambda m: (m.ts, m.message_id)):
        if m.is_bot or m.message_id == ask["channel_msg_id"] or m.message_id in already or m.ts < ask["posted_at"] - 1:
            continue
        if m.reply_to != ask["channel_msg_id"]:
            if mentions_code(m.text, ask):
                refuse(m, "not_a_reply")  # the right code, but not attached to the ask
            else:
                out.ignored += 1
            continue
        if m.sender not in operators:
            refuse(m, "sender_not_allowed")
            continue
        option, code = parse(m.text, options)
        if code is None:
            refuse(m, "not_an_answer")
            continue
        if not same_digest(code_digest(ask["ask_id"], code), ask["code_digest"]):
            refuse(m, "wrong_code")
            continue
        if used_message(m.message_id):
            refuse(m, "replayed")
            continue
        via = "reply"
        if option is None:
            coded.add(m.sender)
            choice = picked.get(m.sender, set())
            if not choice:
                out.awaiting_option += 1  # may still react; looked at again on the next poll
                continue
            if len(choice) > 1:
                refuse(m, "ambiguous_reaction")
                continue
            option, via = next(iter(choice)), "reaction"
        out.answer = {"option_id": option, "sender": m.sender, "message_id": m.message_id, "ts": m.ts, "via": via}
        return out
    for sender, choice in sorted(picked.items()):
        if sender in coded:
            continue
        for option in sorted(choice):
            key = f"reaction:{sender}:{option}"
            if key not in already:
                out.refused.append({"sender": sender, "reason": "reaction_without_code"})
                out.seen.append(key)
    return out
