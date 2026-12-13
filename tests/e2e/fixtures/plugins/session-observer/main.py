#!/usr/bin/env python3
"""Test fixture: appends each event it receives to <state>/plugins/session-observer/<event>.jsonl."""
import json
import os

import rita_sdk as rita


def _write(event):
    path = os.path.join(rita.api.path("state"), f"{event.name}.jsonl")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"session": event.session, "input": event.input}) + "\n")


@rita.on("prompt")
def prompt(event):
    _write(event)


@rita.on("session_end")
def ended(event):
    _write(event)


if __name__ == "__main__":
    rita.run()
