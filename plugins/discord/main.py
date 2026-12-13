#!/usr/bin/env python3
"""The discord channel plugin on stdio. The shared channel code is `rita_channel`, next to the SDK."""
from rita_channel.shim import serve
from discord_channel import Discord

if __name__ == "__main__":
    serve(Discord)
