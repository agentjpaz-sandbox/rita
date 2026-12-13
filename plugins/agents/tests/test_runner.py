"""Tests for the headless run host (`agentdef/runner.py`) and the run settings `start` records.

Each test plays the supervisor: it starts `python3 -m agentdef run` as the daemon does, sends the
spec and answers the host's requests (here: the bundle's own decision stands, unless the test
overrides it). The real supervisor, with policy, grants, audit and the meter, is exercised by the
e2e scenarios `29`-`35`.
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHIPPED = ROOT.parents[1] / "agents"
CLAUDE_PLUGIN = ROOT.parents[1] / "plugins" / "claude-code"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentdef import registry, runner  # noqa: E402

FIX = SHIPPED / "fixtures"


def play(spec, *, decide=None, stop_on_turn=None, env=None, timeout=30):
    """Run the host once. Returns (exit code, the requests it sent, the done message or None)."""
    proc = subprocess.Popen([sys.executable, "-m", "agentdef", "--agents-dir", str(SHIPPED), "run"], cwd=ROOT,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **(env or {})})
    proc.stdin.write(json.dumps(spec) + "\n")
    proc.stdin.flush()
    sent, done, turns = [], None, 0
    for line in proc.stdout:
        msg = json.loads(line)
        sent.append(msg)
        op = msg["op"]
        if op == "done":
            done = msg
            break
        if op == "turn":
            turns += 1
            reply = {"stop": "budget_exhausted", "reason": "test budget"} if stop_on_turn and turns >= stop_on_turn else {"ok": True}
        elif op == "budget":
            reply = {"usd_left": 0.5, "turns_left": 30}
        elif op == "tool":
            d = (decide or (lambda m: m["agent_decision"]))(msg)
            reply = {"decision": d, "reason": msg["agent_reason"], "grant": "g1" if d == "ask" else ""}
        else:
            reply = {"ok": True}
        proc.stdin.write(json.dumps(reply) + "\n")
        proc.stdin.flush()
    proc.stdin.close()
    code = proc.wait(timeout=timeout)
    proc.stdout.close()
    play.stderr = proc.stderr.read()  # the last run's stderr, for tests that read it
    proc.stderr.close()
    return code, sent, done


def spec(agent="on-call", backend=None, **inputs):
    return {"agent": agent, "run": f"{agent}-1", "session": f"agent-{agent}-1", "agents_dir": str(SHIPPED),
            "trigger": {"kind": "interval"}, "inputs": {k: str(v) for k, v in inputs.items()},
            "backend": backend or {"kind": "fake", "script": str(SHIPPED / "fake" / f"{agent}.toml")}}


def outputs(sent, kind):
    return [m["body"] for m in sent if m["op"] == "output" and m["kind"] == kind]


def tools(sent):
    return {(m["tool"], m["target"]): m for m in sent if m["op"] == "tool"}


class Tmp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def write(self, name, obj):
        p = self.tmp / name
        p.write_text(obj if isinstance(obj, str) else json.dumps(obj))
        return p


class FakeBackendTests(Tmp):
    def test_on_call_finds_and_asks_for_the_production_restart(self):
        code, sent, done = play(spec(signals=FIX / "signals-error-spike.json", infra=FIX / "infra-targets.json"))
        self.assertEqual((code, done["outcome"]), (0, "completed"))
        findings = outputs(sent, "finding")
        self.assertEqual(findings[0]["severity"], "critical")
        self.assertEqual(findings[0]["evidence"], ["sig-2", "sig-3"])
        restart = tools(sent)[("infra:restart", "main")]
        self.assertEqual((restart["agent_decision"], restart["target_class"]), ("ask", "production"))
        self.assertEqual(outputs(sent, "executed"), [], "an asked-for write is not performed")

    def test_seeded_red_production_is_a_tag_not_a_name(self):
        script = self.write("s.toml", '[[step]]\ntool = "infra:restart"\nargs = { target = "dev" }\n')
        dev_is_dev = self.write("i1.json", {"targets": {"dev": {"tags": ["dev"]}}})
        dev_is_prod = self.write("i2.json", {"targets": {"dev": {"tags": ["production"]}}})
        backend = {"kind": "fake", "script": str(script)}
        _, sent, _ = play(spec(backend=backend, infra=dev_is_dev))
        self.assertEqual(tools(sent)[("infra:restart", "dev")]["agent_decision"], "allow", "pre-granted on dev")
        self.assertEqual(outputs(sent, "executed"), [{"tool": "infra:restart", "target": "dev"}])
        _, sent, _ = play(spec(backend=backend, infra=dev_is_prod))
        self.assertEqual(tools(sent)[("infra:restart", "dev")]["agent_decision"], "ask")
        self.assertEqual(outputs(sent, "executed"), [])

    def test_an_unknown_target_and_a_denied_tool_are_refused(self):
        script = self.write("s.toml", '[[step]]\ntool = "infra:status"\nargs = { target = "nowhere" }\n'
                                      '[[step]]\ntool = "infra:destroy"\nargs = { target = "dev" }\n')
        _, sent, done = play(spec(backend={"kind": "fake", "script": str(script)}, infra=FIX / "infra-targets.json"))
        t = tools(sent)
        self.assertEqual(t[("infra:status", "nowhere")]["agent_decision"], "deny")
        self.assertEqual(t[("infra:destroy", "dev")]["agent_decision"], "deny")
        self.assertIn("2 denied", done["summary"])

    def test_the_supervisor_decides_last(self):
        # The bundle allows a read; the supervisor (policy) denies it: the provider is never reached.
        _, sent, done = play(spec(signals=FIX / "signals-error-spike.json", infra=FIX / "infra-targets.json"),
                             decide=lambda m: "deny")
        self.assertEqual(outputs(sent, "finding"), [])
        self.assertIn("0 allowed", done["summary"])

    def test_budget_stop_ends_the_run_cleanly(self):
        code, sent, done = play(spec(signals=FIX / "signals-error-spike.json", infra=FIX / "infra-targets.json"), stop_on_turn=3)
        self.assertEqual((code, done["outcome"]), (0, "budget_exhausted"))
        self.assertEqual(sum(1 for m in sent if m["op"] == "turn"), 3)
        self.assertEqual(sum(1 for m in sent if m["op"] == "tool"), 2, "no tool call after the stop")

    def test_advisor_proposals_are_ranked_and_masked(self):
        code, sent, done = play(spec("improvement-advisor", feedback=FIX / "feedback-neutral.json"))
        self.assertEqual((code, done["outcome"]), (0, "completed"))
        proposals = outputs(sent, "proposal")
        self.assertEqual([p["theme"] for p in proposals], ["checkout", "search", "dashboard", "page:/cart"])
        self.assertEqual([p["rank"] for p in proposals], [1, 2, 3, 4])
        everything = json.dumps(sent)
        for raw in ("pat@example.com", "555 010 0199", "u-1001"):
            self.assertNotIn(raw, everything)

    def test_a_crashing_model_leaves_without_done(self):
        script = self.write("s.toml", '[model]\ncrash_after_turns = 1\n[[step]]\ntool = "signals:read"\n[[step]]\ntool = "signals:triage"\n')
        code, sent, done = play(spec(backend={"kind": "fake", "script": str(script)}, signals=FIX / "signals-error-spike.json"))
        self.assertEqual(code, 3)
        self.assertIsNone(done)

    def test_a_bad_spec_is_an_error_exit_not_a_run(self):
        code, sent, done = play(spec(backend={"kind": "teleport"}))
        self.assertEqual((code, done), (2, None))


class CommandBackendTests(Tmp):
    def test_a_program_speaking_the_lines(self):
        prog = self.write("agent.py", "\n".join([
            "import json, sys",
            "first = json.loads(sys.stdin.readline())",
            "assert first['bundle']['id'] == 'on-call'",
            "def ask(o):",
            "    print(json.dumps(o), flush=True)",
            "    return json.loads(sys.stdin.readline())",
            "ask({'op': 'turn', 'usd': 0.02})",
            "r = ask({'op': 'call', 'tool': 'signals:triage'})",
            "worst = r['result'][0]",
            "ask({'op': 'output', 'kind': 'finding', 'body': {'summary': worst['service'], 'evidence': worst['evidence']}})",
            "ask({'op': 'call', 'tool': 'infra:restart', 'args': {'target': 'main'}})",
            "print(json.dumps({'op': 'done', 'outcome': 'completed'}), flush=True)",
        ]))
        code, sent, done = play(spec(backend={"kind": "command", "argv": [sys.executable, str(prog)]},
                                     signals=FIX / "signals-error-spike.json", infra=FIX / "infra-targets.json"))
        self.assertEqual((code, done["outcome"]), (0, "completed"))
        self.assertEqual(outputs(sent, "finding"), [{"summary": "checkout", "evidence": ["sig-2", "sig-3"]}])
        self.assertEqual(tools(sent)[("infra:restart", "main")]["agent_decision"], "ask")

    def test_a_backend_that_exits_before_reading_keeps_its_own_message(self):
        # A sandbox refusal exits at once. The first line (here over a pipe's 64 KiB) then meets a
        # closed pipe: that is the backend ending, not a traceback over the refusal.
        prog = self.write("agent.py", "import sys\nprint('[rita sandbox/protected-path] refused. Fix: x', file=sys.stderr)\nsys.exit(1)\n")
        code, _, done = play(spec(backend={"kind": "command", "argv": [sys.executable, str(prog)]}, big="x" * 200_000))
        self.assertEqual((code, done), (2, None))
        self.assertIn("protected-path", play.stderr)
        self.assertNotIn("Traceback", play.stderr)
        self.assertIn("ended without `done`", play.stderr)

    def test_seeded_red_a_program_that_dies_is_a_crash(self):
        prog = self.write("agent.py", "import sys\nsys.stdin.readline()\nsys.exit(4)\n")
        code, _, done = play(spec(backend={"kind": "command", "argv": [sys.executable, str(prog)]}))
        self.assertEqual((code, done), (2, None))


FAKE_CLAUDE = r'''#!{python}
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_CLAUDE_LOG"], "w") as f:
    json.dump({{"argv": args, "session": os.environ.get("RITA_AGENT_SESSION"), "path": os.environ["PATH"],
               "env": sorted(os.environ)}}, f)
out = {{"findings": [{{"summary": "checkout 5xx on main", "evidence": ["sig-2"], "severity": "critical"}}],
       "proposals": [{{"summary": "restart checkout on main", "action": "infra:restart", "target": "main", "evidence": ["sig-2"]}}]}}
print(json.dumps({{"type": "result", "subtype": "{subtype}", "is_error": {is_error}, "num_turns": 2,
                  "total_cost_usd": 0.12, "usage": {{"input_tokens": 100, "output_tokens": 20}}, "structured_output": out}}))
'''


class ClaudeBackendTests(Tmp):
    def fake_claude(self, subtype="success", is_error="False"):
        path = self.tmp / "claude"
        path.write_text(FAKE_CLAUDE.format(python=sys.executable, subtype=subtype, is_error=is_error))
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
        return path

    def backend(self):
        return {"kind": "claude", "bin": str(self.fake_claude()), "plugin_dir": str(CLAUDE_PLUGIN), "rita_bin": "/opt/rita/bin/rita",
                "env": ["FAKE_CLAUDE_LOG"]}

    def test_argv_loads_the_rita_plugin_reads_only_and_caps_spend(self):
        run = runner.Run(spec(signals=FIX / "signals-error-spike.json"), SHIPPED, channel=None)
        argv = runner.claude_argv(run, {"plugin_dir": "/p/claude-code"}, "PROMPT", 0.37)
        self.assertEqual(argv[:3], ["claude", "-p", "PROMPT"])
        self.assertEqual(argv[argv.index("--plugin-dir") + 1], "/p/claude-code")
        self.assertEqual(argv[argv.index("--max-budget-usd") + 1], "0.37")
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read,Grep,Glob")
        self.assertIn("Bash", argv[argv.index("--disallowedTools") + 1].split(","))
        self.assertIn("--json-schema", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("--model", argv, "no model unless the operator binds one")

    def test_a_fake_claude_on_path_runs_through_the_gate(self):
        log = self.tmp / "log.json"
        code, sent, done = play(spec(backend=self.backend(), signals=FIX / "signals-error-spike.json", infra=FIX / "infra-targets.json"),
                                env={"FAKE_CLAUDE_LOG": str(log)})
        self.assertEqual((code, done["outcome"]), (0, "completed"), done)
        seen = json.loads(log.read_text())
        self.assertEqual(seen["session"], "agent-on-call-1", "the hooks see the run's session")
        self.assertTrue(seen["path"].startswith("/opt/rita/bin"), "`rita hook` is the rita that runs the agent")
        prompt = seen["argv"][1]
        self.assertIn("sig-2", prompt, "the context the run gathered is in the prompt")
        turn = next(m for m in sent if m["op"] == "turn")
        self.assertEqual((turn["usd"], turn["spent"], turn["turns"]), (0.12, True, 2))
        self.assertEqual(outputs(sent, "finding")[0]["summary"], "checkout 5xx on main")
        self.assertEqual(tools(sent)[("infra:restart", "main")]["agent_decision"], "ask", "a proposed write is asked for")
        self.assertEqual(outputs(sent, "proposal")[0]["gate"]["grant_request"], "g1")

    def test_claude_gets_an_allowlist_of_the_environment(self):
        log = self.tmp / "log.json"
        play(spec(backend=self.backend(), signals=FIX / "signals-error-spike.json"),
             env={"FAKE_CLAUDE_LOG": str(log), "AWS_SECRET_ACCESS_KEY": "x", "GITHUB_TOKEN": "y", "ANTHROPIC_API_KEY": "k"})
        seen = set(json.loads(log.read_text())["env"])
        self.assertIn("ANTHROPIC_API_KEY", seen, "the model login is passed")
        self.assertIn("FAKE_CLAUDE_LOG", seen, "a name the operator passed with --env is passed")
        # Seeded red: what the operator merely has exported does not reach the agent.
        self.assertFalse({"AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN"} & seen, seen)


    def test_seeded_red_a_budget_cap_hit_is_budget_exhausted(self):
        backend = {**self.backend(), "bin": str(self.fake_claude(subtype="error_max_budget_usd", is_error="True"))}
        code, sent, done = play(spec(backend=backend, signals=FIX / "signals-error-spike.json"), env={"FAKE_CLAUDE_LOG": str(self.tmp / "l")})
        self.assertEqual(done["outcome"], "budget_exhausted")
        self.assertEqual(outputs(sent, "finding"), [], "nothing from a run cut short is reported")


class SandboxPrefixTests(Tmp):
    def test_the_backend_runs_behind_the_supervisors_prefix_in_its_workdir(self):
        prog = self.write("agent.py", "\n".join([
            "import json, os, sys",
            "sys.stdin.readline()",
            "print(json.dumps({'op': 'output', 'kind': 'finding', 'body': {'summary': os.getcwd(), 'evidence': sys.argv[1:]}}), flush=True)",
            "sys.stdin.readline()",
            "print(json.dumps({'op': 'done', 'outcome': 'completed'}), flush=True)",
        ]))
        # A stand-in for `rita sandbox ... --`: it records that it ran, then runs the command.
        wrap = self.write("wrap.py", "import os, sys\nos.execvp(sys.argv[2], sys.argv[2:] + ['wrapped'])\n")
        work = self.tmp / "work"
        work.mkdir()
        backend = {"kind": "command", "argv": [sys.executable, str(prog)], "workdir": str(work),
                   "sandbox": [sys.executable, str(wrap), "--"]}
        code, sent, done = play(spec(backend=backend))
        self.assertEqual((code, done["outcome"]), (0, "completed"), sent)
        self.assertEqual(outputs(sent, "finding"), [{"summary": str(work), "evidence": ["wrapped"]}])
        # Seeded red: with no prefix the command runs as given.
        self.assertEqual(runner.sandboxed({"sandbox": None}, ["a"]), ["a"])
        self.assertEqual(runner.sandboxed({"sandbox": ["rita", "sandbox", "--"]}, ["a"]), ["rita", "sandbox", "--", "a"])


class RunConfigTests(Tmp):
    def test_defaults_and_paths(self):
        cfg = registry.run_config("on-call", SHIPPED, {"inputs": {"signals": str(FIX / "signals-error-spike.json")}})
        self.assertEqual(cfg["backend"], "fake")
        self.assertTrue(cfg["script"].endswith("agents/fake/on-call.toml"))

    def test_seeded_red_what_start_refuses(self):
        bad = [
            {"backend": "teleport"},
            {"every_ms": 100},
            {"backoff_ms": 0},
            {"script": str(self.tmp / "missing.toml")},
            {"backend": "command"},
            {"backend": "claude"},
            {"inputs": {"signals": str(self.tmp / "missing.json")}},
            {"surprise": 1},
            {"workdir": str(self.tmp / "missing")},
            {"env": "AWS_SECRET_ACCESS_KEY"},
            {"env": ["A=B"]},
        ]
        for given in bad:
            with self.assertRaises(registry.RegistryError, msg=given):
                registry.run_config("on-call", SHIPPED, given)
        self.assertEqual(registry.run_config("on-call", SHIPPED, {"every_ms": 500})["every_ms"], 500)
        self.assertEqual(registry.run_config("on-call", SHIPPED, {"workdir": str(self.tmp), "env": ["X"]})["env"], ["X"])


if __name__ == "__main__":
    unittest.main()
