import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "..", "..", "sdk", "python"))

from meter.ledger import Meter  # noqa: E402
from meter.pricing import PriceTable  # noqa: E402
from meter.store import MemoryStore  # noqa: E402

NOW = 1_800_000_000.0  # 2027-01-15T08:00:00Z
DAY = "2027-01-15"
PRICES = os.path.join(ROOT, "prices.toml")


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def meter(store=None, clock=None, prices=None):
    return Meter(store or MemoryStore(), prices or PriceTable.load(PRICES), clock or Clock())


def call(**over):
    record = {
        "plugin": "scout", "purpose": "router", "provider": "vendor", "model_key": "balanced", "billing": "api",
        "tokens_in_uncached": 1_000_000, "tokens_out": 100_000, "session_id": "s1",
    }
    record.update(over)
    return record
