#!/usr/bin/env python3
"""themes: the only file of this plugin that speaks the protocol. Logic lives in rita_themes/.

Replies carry canonical field names only; no theme word is ever a key. `rita theme` passes the
operator's own local file as `args.local_file` (the core has no verb for it); `[config.themes]
theme_dirs` adds directories of personal themes.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import rita_sdk as rita  # noqa: E402

from rita_themes import theme as T  # noqa: E402


def _dirs():
    return [T.default_dir()] + list(rita.api.config("theme_dirs") or [])


def _guard(fn):
    def wrapped(args):
        try:
            return fn(args)
        except T.ThemeError as e:
            raise rita.ActionError("theme_error", str(e))
    wrapped.__name__ = fn.__name__
    return wrapped


@rita.action("list")
@_guard
def list_themes(args):
    active = T.active_name(args.get("local_file"), plain=bool(args.get("plain")))
    return {"themes": [{"name": n, "path": p, "active": n == active} for n, p in sorted(T.find(_dirs()).items())]}


@rita.action("check")
@_guard
def check(args):
    problems = T.check(args.get("files") or sorted(T.find(_dirs()).values()))
    return {"ok": not problems, "problems": problems}


@rita.action("explain")
@_guard
def explain(args):
    active = T.active_name(args.get("local_file"), plain=bool(args.get("plain")))
    found = T.explain(str(args.get("word", "")), active=active, dirs=_dirs())
    if not found:
        raise rita.ActionError("unknown_word", "no theme has this word")
    return {"readings": found}


@rita.action("use")
@_guard
def use(args):
    if not args.get("local_file"):
        raise rita.ActionError("no_local_file", "no local file was given to write display.theme to")
    theme = T.use(str(args.get("name", "")), args["local_file"], _dirs())
    return {"theme": theme.name, "mapping": theme.mapping()}


@rita.action("render")
@_guard
def render(args):
    name = "plain" if args.get("plain") else args.get("theme") or T.active_name(args.get("local_file"))
    return {"text": T.load(name, _dirs()).render(str(args.get("text", "")), machine=bool(args.get("machine")))}


if __name__ == "__main__":
    rita.run()
