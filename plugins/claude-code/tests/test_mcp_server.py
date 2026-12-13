"""rita's MCP server (scripts/rita_mcp.py) over stdio against the fake `rita`: the handshake, the
four read-only tools, argument checks, and that no call can reach anything but `rita status` and
`rita audit`. Base's tearDown also fails the test on any `rita grant` call.
"""
import json
import re
import pathlib
import subprocess
import sys
import unittest

from test_slash_commands import PLUGIN, SNAPSHOT, Base

SERVER = PLUGIN / "scripts/rita_mcp.py"
ROWS = [
    {"seq": 1, "session": "s-1", "event": "pre_tool", "tool": "Bash", "decision": "allow", "rule": "", "input_hash": "aa"},
    {"seq": 2, "session": "s-1", "event": "pre_tool", "tool": "Bash", "decision": "deny", "rule": "no-rm-rf-root-or-home", "input_hash": "bb"},
    {"seq": 3, "session": "s-2", "event": "prompt", "tool": "", "decision": "allow", "rule": "", "input_hash": "cc"},
]


class Mcp(Base):
    def setUp(self):
        super().setUp()
        audit = self.tmp / "audit.json"
        audit.write_text(json.dumps(ROWS))
        self.env["FAKE_RITA_AUDIT"] = str(audit)

    def session(self, *messages):
        """Run the server over one stdin; return the replies by id."""
        lines = [json.dumps(m) if isinstance(m, dict) else m for m in messages]
        p = subprocess.run([sys.executable, str(SERVER)], input="\n".join(lines) + "\n", capture_output=True,
                           text=True, env=self.env, cwd=self.tmp, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        replies = [json.loads(line) for line in p.stdout.splitlines()]
        return {r.get("id"): r for r in replies}

    def call(self, name, arguments=None):
        r = self.session({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": name, "arguments": arguments or {}}})[1]["result"]
        return r, (None if r.get("isError") else json.loads(r["content"][0]["text"]))

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_handshake_and_tool_list(self):
        r = self.session(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "ping"},
            {"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
            "not json",
        )
        init = r[1]["result"]
        self.assertEqual((init["protocolVersion"], init["serverInfo"]["name"]), ("2025-06-18", "rita"))
        self.assertIn("tools", init["capabilities"])
        tools = r[2]["result"]["tools"]
        self.assertEqual(sorted(t["name"] for t in tools), ["audit", "grants", "spend", "status"])
        for t in tools:
            self.assertTrue(t["annotations"]["readOnlyHint"], t["name"])
            self.assertFalse(t["annotations"]["destructiveHint"], t["name"])
        self.assertEqual(r[3]["result"], {})
        self.assertEqual(r[4]["error"]["code"], -32601)
        self.assertEqual(r[None]["error"]["code"], -32700)
        self.assertEqual(self.calls(), [], "listing tools runs nothing")

    def test_status_grants_and_spend_come_from_rita_status(self):
        _, status = self.call("status", {"denies": 3})
        self.assertEqual(status["profile"]["name"], "e2e")
        _, grants = self.call("grants")
        self.assertEqual([g["id"] for g in grants["pending"]], ["g-7f3a"])
        self.assertIn("rita grant approve <id>", grants["how_to_approve"])
        self.assertEqual(grants["recent_denies"], SNAPSHOT["denies"])
        _, spend = self.call("spend")
        self.assertEqual((spend["today_usd"], spend["budget_usd_per_day"], spend["left_usd"]), (1.25, 5.0, 3.75))
        self.assertEqual(self.calls(), [["status", "--json", "--denies", "3"]] + [["status", "--json", "--denies", "5"]] * 2)

    def test_audit_query_filters_by_session_and_decision(self):
        _, out = self.call("audit", {"session": "s-1", "decision": "deny", "limit": 5})
        self.assertEqual([r["seq"] for r in out["rows"]], [2])
        _, out = self.call("audit")
        self.assertEqual([r["seq"] for r in out["rows"]], [1, 2, 3])
        self.assertEqual(self.calls(), [["audit", "--json", "-n", "5", "--session", "s-1", "--decision", "deny"],
                                        ["audit", "--json", "-n", "20"]])

    def test_red_bad_arguments_run_nothing(self):
        for name, args in [("audit", {"session": "--profile=none"}), ("audit", {"session": "s; rm -rf /"}),
                           ("audit", {"decision": "approve"}), ("audit", {"limit": 10_000}), ("audit", {"limit": True}),
                           ("status", {"denies": -1}), ("grants", {"approve": "g-7f3a"}), ("spend", {"cmd": "grant"})]:
            r, _ = self.call(name, args)
            self.assertTrue(r["isError"], (name, args))
        self.assertEqual(self.calls(), [], "a refused argument never reaches rita")

    def test_red_no_tool_approves_or_writes(self):
        for name in ("approve", "grant", "deny", "revoke", "set_switch", "policy_approve"):
            r, _ = self.call(name, {"id": "g-7f3a"})
            self.assertTrue(r["isError"], name)
            self.assertIn("operator", r["content"][0]["text"])
        self.assertEqual(self.calls(), [])
        # Static: the only rita subcommands in the server's source are status and audit.
        source = SERVER.read_text()
        self.assertEqual(sorted(set(re.findall(r'run_rita\(\s*"(\w+)"|argv = \["(\w+)"', source))),
                         [("", "audit"), ("status", "")])
        self.assertNotIn("operator.token", source)

    def test_rita_unavailable_is_an_error_that_names_the_fix(self):
        self.env["FAKE_RITA_FAIL"] = "1"
        r, _ = self.call("status")
        self.assertTrue(r["isError"])
        self.assertIn("Fix:", r["content"][0]["text"])

    def test_the_plugin_registers_the_server(self):
        servers = json.loads((PLUGIN / ".mcp.json").read_text())["mcpServers"]
        self.assertEqual(list(servers), ["rita"])
        self.assertEqual(servers["rita"]["args"], ["${CLAUDE_PLUGIN_ROOT}/scripts/rita_mcp.py"])


if __name__ == "__main__":
    unittest.main()
