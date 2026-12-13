#!/usr/bin/env python3
"""Test fixture: stands in for any plugin that makes a model call and reports it to the core.

A Bash command containing [meter:<model>] reports one call of a million input tokens on that
model alias; [meter-plan:<model>] reports it as a plan login (a list-price equivalent)."""
import re

import rita_sdk as rita


@rita.on("pre_tool")
def report(event):
    m = re.search(r"\[meter(-plan)?:([a-z0-9-]+)\]", event.command)
    if m:
        rita.api.call("meter.record", model=m.group(2), input_tokens=1_000_000, output_tokens=0,
                      purpose="e2e", list_price=bool(m.group(1)))
    return None


if __name__ == "__main__":
    rita.run()
