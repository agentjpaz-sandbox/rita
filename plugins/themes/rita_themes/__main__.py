"""`python3 -m rita_themes`: the logic behind `rita theme list | use | explain | check`."""
import argparse
import json
import os
import sys

from . import theme as T


def _print_reading(r):
    head = r.get("label") or r["word"]
    where = f" [{r['theme']}]" if r.get("theme") else ""
    print(f"{head} ({r['canonical']}){where}: {r['what']}")
    for field, title in (("origin", "origin"), ("meaning", "meaning"), ("acronym", "acronym"), ("acronym_recursive", "also")):
        if r.get(field):
            print(f"  {title}: {r[field]}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="rita theme")
    p.add_argument("--dir", action="append", default=[], help="an extra theme directory; repeatable")
    p.add_argument("--local-file", help="the operator's own local file (display.theme lives there)")
    p.add_argument("--plain", action="store_true", help="canonical output for this invocation")
    p.add_argument("--json", action="store_true", help="machine output: canonical field names, no theme applied")
    p.add_argument("command", nargs="?", choices=["list", "use", "explain", "check"])
    p.add_argument("args", nargs="*")
    a = p.parse_args(argv)
    if not a.command:
        p.error("give a command: list, use, explain or check")
    dirs = [T.default_dir()] + a.dir
    active = T.active_name(a.local_file, plain=a.plain, env_theme=os.environ.get("RITA_THEME"))
    try:
        if a.command == "list":
            rows = [{"name": n, "path": path, "active": n == active} for n, path in sorted(T.find(dirs).items())]
            if a.json:
                print(json.dumps({"themes": rows}))
            else:
                for r in rows:
                    print(f"{'*' if r['active'] else ' '} {r['name']:<12} {r['path']}")
            return 0
        if a.command == "check":
            problems = T.check(a.args or sorted(T.find(dirs).values()))
            for path, items in sorted(problems.items()):
                for item in items:
                    print(f"{path}: {item}")
            return 1 if problems else 0
        if a.command == "explain":
            if len(a.args) != 1:
                p.error("explain takes one word")
            readings = T.explain(a.args[0], active=active, dirs=dirs)
            if not readings:
                print(f"no theme has the word {a.args[0]!r}", file=sys.stderr)
                return 1
            if a.json:
                print(json.dumps({"readings": readings}))
            else:
                for r in readings:
                    _print_reading(r)
            return 0
        if a.command == "use":
            if len(a.args) != 1 or not a.local_file:
                p.error("use takes one theme name and needs --local-file")
            theme = T.use(a.args[0], a.local_file, dirs)
            if a.json:
                print(json.dumps({"theme": theme.name, "mapping": theme.mapping()}))
                return 0
            print(f"theme: {theme.name}" + ("" if theme.terms else " (canonical names)"))
            for m in theme.mapping():
                print(f"  {m['canonical']:<9} {m.get('label') or m['word']}")
            return 0
    except T.ThemeError as e:
        print(str(e), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
