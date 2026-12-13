"""Redaction of secrets in text that is about to leave the machine.

The core masks first (its tokens look like `<secret:aws-access-key:3fa9c1>` and pass through
untouched). This is the channel's own second pass: it cannot be switched off, and a message that
still shows a secret shape after it is not sent at all.
"""
import re

# (kind, pattern, group that holds the value; 0 = whole match)
_PATTERNS = [
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"), 0),
    ("url-credentials", re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/:@]+:([^\s/@]+)@", re.I), 1),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), 0),
    ("bearer", re.compile(r"\b(?:bearer|token|basic|bot)\s+([A-Za-z0-9._~+/=-]{16,})", re.I), 1),
    ("model-key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), 0),
    ("forge-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{20,})"), 0),
    ("chat-token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"), 0),
    ("chat-webhook", re.compile(r"\bhttps://(?:hooks\.slack\.com/services|discord(?:app)?\.com/api/webhooks)/[^\s>|]+"), 0),
    ("chat-token", re.compile(r"\b[A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}"), 0),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), 0),
    ("cloud-key", re.compile(r"\bAIza[A-Za-z0-9_-]{30,}"), 0),
    ("assigned-secret", re.compile(r"\b[A-Za-z][A-Za-z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?)=(\"[^\"]*\"|'[^']*'|[^\s\[<][^\s]*)", re.I), 1),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), 0),
]
_LONG = re.compile(r"\b[A-Za-z0-9_-]{32,}\b")
_MARK = re.compile(r"\[redacted:[a-z-]+\]")
# A token the core's masker already put in place of a value: left alone, never re-read as a secret.
_CORE_TOKEN = re.compile(r"<[A-Za-z][A-Za-z0-9_-]*(?::[A-Za-z0-9_-]+)?:[0-9a-f]{6,16}>")


def _long_secret(word):
    """A long run of mixed letters and digits: likely a key, not a word or a hex digest of a commit."""
    return bool(re.search(r"[0-9]", word)) and bool(re.search(r"[a-z]", word)) and bool(re.search(r"[A-Z]", word))


def _spans(text, literals):
    out = []
    for value in literals:
        if value and len(value) >= 6:
            start = text.find(value)
            while start != -1:
                out.append((start, start + len(value), "secret"))
                start = text.find(value, start + 1)
    for kind, pattern, group in _PATTERNS:
        for m in pattern.finditer(text):
            if kind == "bearer" and not re.search(r"[0-9]", m.group(group)):
                continue  # "token authentication-required" is prose, not a credential
            if m.end(group) > m.start(group):
                out.append((m.start(group), m.end(group), kind))
    for m in _LONG.finditer(text):
        if _long_secret(m.group(0)):
            out.append((m.start(), m.end(), "long-secret"))
    protected = [(m.start(), m.end()) for m in _CORE_TOKEN.finditer(text)] + [(m.start(), m.end()) for m in _MARK.finditer(text)]
    return [s for s in out if not any(a <= s[0] and s[1] <= b for a, b in protected)]


def findings(text, literals=()):
    """Kinds of secret still visible in `text` (never the values). Empty means clean."""
    return sorted({kind for _, _, kind in _spans(text or "", literals)})


def redact(text, literals=()):
    """Replace every secret shape, and every literal in `literals`, with `[redacted:<kind>]`.

    Returns (clean_text, kinds_redacted).
    """
    text = text or ""
    spans = sorted(_spans(text, literals))
    if not spans:
        return text, []
    merged = []
    for start, end, kind in spans:
        if merged and start < merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end, merged[-1][2])
            continue
        merged.append((start, end, kind))
    out, pos = [], 0
    for start, end, kind in merged:
        out.append(text[pos:start])
        out.append(f"[redacted:{kind}]")
        pos = end
    out.append(text[pos:])
    return "".join(out), sorted({k for _, _, k in merged})
