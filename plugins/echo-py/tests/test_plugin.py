"""Tests for echo-py. Run with `rita test echo-py`."""
import importlib.util
import pathlib
import unittest

import rita_sdk as rita

HERE = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("plugin_main", HERE / "main.py")
spec.loader.exec_module(importlib.util.module_from_spec(spec))


def bash(command):
    return {"tool_name": "Bash", "tool_input": {"command": command}}


class EchoTest(unittest.TestCase):
    def test_allows_an_ordinary_command(self):
        self.assertEqual(rita.simulate("pre_tool", bash("ls -la")), {})

    def test_seeded_red_denies_the_word(self):
        out = rita.simulate("pre_tool", bash("printf echo-deny"))
        self.assertEqual(out["decision"], "deny")
        self.assertEqual(out["rule"], "echo-word")

    def test_reads_the_word_from_config(self):
        self.assertEqual(rita.simulate("pre_tool", bash("say zebra"), config={"deny_word": "zebra"})["decision"], "deny")
        self.assertEqual(rita.simulate("pre_tool", bash("printf echo-deny"), config={"deny_word": "zebra"}), {})

    def test_says_it_is_loaded_and_counts(self):
        self.assertEqual(rita.simulate("session_start", {}), {"context": "echo-py is loaded."})
        self.assertEqual(rita.simulate_invoke("count"), {"result": {"denied": 0}})


if __name__ == "__main__":
    unittest.main()
