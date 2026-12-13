#!/usr/bin/env python3
"""echo-py: the example plugin for the Python SDK. See README.md."""
import rita_sdk as rita


@rita.on("session_start")
def hello(event):
    return rita.context("echo-py is loaded.")


@rita.on("pre_tool")
def check(event):
    word = rita.api.config("deny_word") or "echo-deny"
    if word in event.command:
        rita.api.store_put("denied", (rita.api.store_get("denied") or 0) + 1)
        return rita.deny(
            f"echo-py: the command contains {word!r}.",
            rule="echo-word",
            fix="Remove the word and run the command again.",
        )
    return None


@rita.action("count")
def count(args):
    return {"denied": rita.api.store_get("denied") or 0}


if __name__ == "__main__":
    rita.run()
