"""Command line: `python3 -m agentdef <validate|generate|new|test|list|start|stop|run> ...`.

`rita agent new|test|start|stop|list` runs this module; the plugin's actions call the same functions.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import generate, registry, runner, scaffold, schema, simulate, wire


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentdef", description=__doc__.splitlines()[0])
    parser.add_argument("--agents-dir", type=Path, default=wire.DEFAULT_AGENTS_DIR)
    sub = parser.add_subparsers(dest="command", required=True)
    parser.add_argument("--state-dir", type=Path, help="where started agents are recorded (needed by start, stop; used by list)")
    ls = sub.add_parser("list")
    ls.add_argument("--json", action="store_true")
    st = sub.add_parser("start")
    st.add_argument("id")
    st.add_argument("--run-config", default="{}", help="JSON: how the supervisor runs it (registry.run_config)")
    sub.add_parser("stop").add_argument("id")
    sub.add_parser("run", help="one headless run; the spec arrives on stdin (spawned by the rita daemon)")
    v = sub.add_parser("validate")
    v.add_argument("ids", nargs="*", help="default: every agent in the directory")
    g = sub.add_parser("generate")
    g.add_argument("id")
    g.add_argument("--out", type=Path, help="write the files here instead of printing the bundle")
    n = sub.add_parser("new")
    n.add_argument("id")
    n.add_argument("--from", dest="source", default=scaffold.TEMPLATE, help="an existing agent id, or 'template'")
    n.add_argument("--skill", action="store_true", help="also write a skill skeleton")
    t = sub.add_parser("test")
    t.add_argument("id")
    t.add_argument("--json", action="store_true")
    a = parser.parse_args(argv)

    if a.command == "list":
        try:
            rows = registry.status(a.agents_dir, a.state_dir)
        except registry.RegistryError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if a.json:
            print(json.dumps(rows, indent=2, sort_keys=True))
        else:
            for row in rows:
                print(f"{row['id']:24} {'valid' if row['valid'] else 'INVALID':8} {row['state']:11} {row['started_at'] or '-'}")
        return 0
    if a.command == "run":
        return runner.main(agents_dir=a.agents_dir)
    if a.command in ("start", "stop"):
        if not a.state_dir:
            print(f"{a.command} needs --state-dir", file=sys.stderr)
            return 1
        try:
            if a.command == "start":
                try:
                    run = json.loads(a.run_config)
                except ValueError as exc:
                    raise registry.RegistryError(f"--run-config is not JSON: {exc}") from None
                entry = registry.start(a.id, a.agents_dir, a.state_dir, run=run)
                print(f"{a.id}: {'already ' if entry['already'] else ''}registered at {entry['started_at']}")
                print(f"runner: {entry['runner']}")
                cfg = entry.get("run") or {}
                print(f"backend: {cfg.get('backend', 'fake')}" + (f", every {cfg['every_ms']} ms" if cfg.get("every_ms") else ", on its definition's triggers"))
            else:
                registry.stop(a.id, a.state_dir)
                print(f"{a.id}: stopped")
        except schema.DefinitionError as exc:
            print(f"{a.id} is not started: its definition is invalid.", file=sys.stderr)
            for problem in exc.problems:
                print(f"  - {problem}", file=sys.stderr)
            return 1
        except registry.RegistryError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        return 0
    if a.command == "validate":
        ids = a.ids or schema.list_ids(a.agents_dir)
        if not ids:
            print(f"no agent definitions in {a.agents_dir}", file=sys.stderr)
            return 1
        bad = 0
        for agent_id in ids:
            try:
                schema.load(agent_id, a.agents_dir)
                print(f"ok       {agent_id}")
            except schema.DefinitionError as exc:
                bad += 1
                print(f"INVALID  {agent_id}")
                for problem in exc.problems:
                    print(f"           - {problem}")
        return 1 if bad else 0
    if a.command == "generate":
        try:
            agent = schema.load(a.id, a.agents_dir)
        except schema.DefinitionError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if a.out:
            for path in generate.write(agent, a.out):
                print(path)
        else:
            print(json.dumps(generate.bundle(agent), indent=2, sort_keys=True))
        return 0
    if a.command == "new":
        try:
            for path in scaffold.new(a.id, a.source, a.agents_dir, skill=a.skill):
                print(path)
        except scaffold.ScaffoldError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"next: edit the definition, replace the scenario stub, then `rita agent test {a.id}`")
        return 0
    report = simulate.test_agent(a.id, a.agents_dir)
    if a.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        for r in report["results"]:
            print(f"{r['state'].upper():7} {r['scenario']} (from {r['from']}) -> {r['outcome']}")
            for failure in r["failures"]:
                print(f"          - {failure}")
        for problem in report.get("error", {}).get("problems", []):
            print(f"ERROR   {problem}")
        print(f"{a.id}: {report['passed']} passed, {report['failed']} failed, {report['stub']} stub (not counted as passes)")
    return 0 if report["ok"] else 1
