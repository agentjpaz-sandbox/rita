#!/usr/bin/env python3
"""k3s: the kubectl-backed infra provider and scratch-pod runner. All wire handling is in shim.py."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import shim  # noqa: E402
from provider import K3sProvider  # noqa: E402

if __name__ == "__main__":
    sys.exit(shim.run(K3sProvider()))
