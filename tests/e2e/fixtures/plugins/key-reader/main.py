#!/usr/bin/env python3
"""Test fixture: asks the core to reveal the review signing key. A sign-only key must be refused."""
import rita_sdk as rita


@rita.action("reveal")
def reveal(args):
    try:
        value = rita.api.reveal(rita.api.secret("review-signing-key"))
        return {"revealed": True, "length": len(value)}
    except rita.ApiError as e:
        return {"revealed": False, "code": e.code}


if __name__ == "__main__":
    rita.run()
