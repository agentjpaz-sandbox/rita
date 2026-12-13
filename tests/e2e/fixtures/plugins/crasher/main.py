#!/usr/bin/env python3
"""Test fixture: a guard that exits when the command contains `crash-now` and stalls on `stall-now`."""
import sys
import time

import rita_sdk as rita


@rita.on("pre_tool")
def check(event):
    if "crash-now" in event.command:
        sys.exit(7)
    if "stall-now" in event.command:
        time.sleep(3)
    return None


if __name__ == "__main__":
    rita.run()
