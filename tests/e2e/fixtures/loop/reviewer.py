#!/usr/bin/env python3
"""A fake review adapter: a clean receipt for exactly the tree it was asked about."""
import json
import sys

req = json.loads(sys.stdin.readline())
print(json.dumps({"digest": f"sha256:fake-review-{req['round']}", "subject_tree": req["tree_sha"], "verdict": "clean"}))
