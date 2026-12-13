"""The plugin imports the standard library and the rita SDK, nothing else. Organisation identifiers
are checked for the whole tree by tools/ratchets.py."""

import os
import unittest

PLUGIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Neutral(unittest.TestCase):
    def test_standard_library_only(self):
        import ast
        import sys

        for root, dirs, files in os.walk(PLUGIN):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for name in files:
                if not name.endswith(".py"):
                    continue
                with open(os.path.join(root, name), encoding="utf-8") as fh:
                    tree = ast.parse(fh.read())
                for node in ast.walk(tree):
                    mods = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module] if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module else []
                    for mod in mods:
                        top = mod.split(".")[0]
                        self.assertTrue(top in sys.stdlib_module_names or top in ("rita_review", "tests", "rita_sdk"), f"{name} imports {mod}")


if __name__ == "__main__":
    unittest.main()
