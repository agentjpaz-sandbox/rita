#!/usr/bin/env python3
"""Test fixture: a router scripted by tags in the prompt.

[router:crash] exits without answering; [router:slow] answers after its deadline has passed;
[router:bad] answers with something that is not decision/v1. Anything else routes by length."""
import sys
import time

import rita_sdk as rita


@rita.on("prompt")
def decide(event):
    text = event.prompt
    if "[router:crash]" in text:
        sys.exit(3)
    if "[router:slow]" in text:
        time.sleep(2)
    if "[router:bad]" in text:
        return {"route": {"v": 9, "route": ""}}
    started = time.perf_counter()
    if len(text.split()) > 40:
        choice = ("deep", "rule: long prompt", ["fast"])
    else:
        choice = ("fast", "rule: short prompt", ["deep"])
    return rita.route(choice[0], kind="build", reason=choice[1], confidence=0.75, layer="rule",
                      alternatives=choice[2], ms=round((time.perf_counter() - started) * 1000, 3))


if __name__ == "__main__":
    rita.run()
