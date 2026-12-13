#!/usr/bin/env python3
"""compose: the Docker Compose infra provider behind `rita deploy single`. All wire handling is in shim.py."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import shim  # noqa: E402
from provider import ComposeProvider  # noqa: E402

if __name__ == "__main__":
    sys.exit(shim.run(ComposeProvider()))
