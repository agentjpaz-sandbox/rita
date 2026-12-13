"""Shared fixtures: a test signing key, fixed clocks, the two scenario diffs."""

import itertools
import os

from rita_review import registry, signer
from rita_review.pipeline import Hooks

HERE = os.path.dirname(os.path.abspath(__file__))
HEAD = "9c4d2e1f0a7b6c5d4e3f2a1b0c9d8e7f6a5b4c3d"
BASE = "3b1f0aa9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b3"
# RFC 8032 TEST 3 seed: a published key, good for tests and for nothing else.
TEST_SEED = bytes.fromhex("c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7")
OTHER_SEED = bytes.fromhex("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb")


def fixture(name):
    with open(os.path.join(HERE, "fixtures", name), encoding="utf-8") as fh:
        return fh.read()


def make_signer(seed=TEST_SEED):
    return signer.PurePythonSigner(seed)


def trusted(seed=TEST_SEED):
    s = make_signer(seed)
    return {signer.key_id(s.public_key()): signer.b64(s.public_key())}


def hooks():
    counter = itertools.count(1)
    return Hooks(now=lambda: "2026-01-02T03:04:05Z", session_factory=lambda: f"review-session-{next(counter)}")


def reg():
    return registry.load()


def finding(**over):
    base = {
        "severity": "important",
        "file": "src/pay.py",
        "line": 41,
        "claim": "Untrusted input is passed to eval, so a caller can run arbitrary code.",
        "evidence": 'src/pay.py:41: discount = eval(request.args.get("discount", "0"))',
        "quote": 'discount = eval(request.args.get("discount", "0"))',
        "counterexample": "discount=__import__('os').system('id')",
        "verification": "VERIFIED",
    }
    base.update(over)
    return base
