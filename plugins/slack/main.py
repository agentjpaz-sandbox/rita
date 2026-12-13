#!/usr/bin/env python3
"""The slack channel plugin on stdio. The shared channel code is `rita_channel`, next to the SDK."""
from rita_channel.shim import serve
from slack_channel import Slack

if __name__ == "__main__":
    serve(Slack)
