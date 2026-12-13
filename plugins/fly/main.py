#!/usr/bin/env python3
"""fly: the flyctl-backed infra provider and Machine reaper. All wire handling is in shim.py."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import shim  # noqa: E402
from provider import FlyProvider  # noqa: E402

if __name__ == "__main__":
    sys.exit(shim.run(FlyProvider()))
