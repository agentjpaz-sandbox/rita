#!/usr/bin/env python3
"""A fake forge adapter: "opens" a draft pull request and refuses anything that is not a draft."""
import json
import sys

req = json.loads(sys.stdin.readline())
if req.get("draft") is not True:
    sys.exit("the fake forge only opens drafts")
print(json.dumps({"pr": 7}))
