"""Canonical JSON: the exact bytes a receipt is hashed and signed over.

Rules (a verifier in any language must reproduce them byte for byte):

- UTF-8, no byte order mark, no trailing newline.
- Object keys sorted by Unicode code point (the same order as sorting their UTF-8 bytes).
- No whitespace: `,` between members and `:` between key and value.
- Strings: `"` and `\\` escaped with a backslash; U+0008, U+000C, U+000A, U+000D, U+0009 as
  `\\b \\f \\n \\r \\t`; every other code point below U+0020 as `\\u00xx` with lowercase hex;
  everything else, including non-ASCII and U+007F, emitted raw.
- Numbers: integers only, in decimal, no leading zeros, no exponent. A float is refused, so two
  languages can never disagree about how to print one.
- `true`, `false`, `null` as usual.

This is what `serde_json::to_vec` prints for a `serde_json::Value` (default `BTreeMap` maps) and
what Python prints with `sort_keys=True, separators=(",", ":"), ensure_ascii=False`.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


class CanonicalError(ValueError):
    """The value cannot be put in canonical form."""


def _check(value: Any, path: str) -> None:
    if value is None or isinstance(value, (bool, str)):
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError as e:
                raise CanonicalError(f"{path}: string is not valid Unicode ({e.reason})") from e
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        raise CanonicalError(f"{path}: floats are not allowed in a sealed body; use integers or strings")
    if isinstance(value, list):
        for i, item in enumerate(value):
            _check(item, f"{path}[{i}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise CanonicalError(f"{path}: object key {key!r} is not a string")
            _check(item, f"{path}.{key}")
        return
    raise CanonicalError(f"{path}: {type(value).__name__} is not a JSON value")


def canonical(value: Any) -> bytes:
    """The canonical bytes of a JSON value. Raises CanonicalError for a float or a non-JSON type."""
    _check(value, "$")
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()
