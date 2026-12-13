"""The raw-fly rule in policy/raw-fly.json (the plugin layer, loaded whenever this provider is
enabled): writes are stopped and pointed at the provider's verbs, reads go through. The engine
matches the rule against each simple command (`argv`); these inputs are single commands, so Python's
`re` sees what the engine sees. The scenarios in scenarios/ run the same rule through the engine."""
import json
import pathlib
import re
import unittest

RULE = json.loads((pathlib.Path(__file__).resolve().parents[1] / "policy/raw-fly.json").read_text())["rules"][0]
PATTERN = re.compile(RULE["pattern"])

BLOCKED = [
    'fly deploy',
    'flyctl deploy -a web --remote-only',
    'fly machine destroy 148e --force',
    'fly m stop 148e',
    'fly -a web scale count 3',
    'fly secrets set KEY=v',
    'fly volumes create data -r ams',
    'fly apps destroy web',
    'fly ssh console',
]
ALLOWED = [
    'fly status -a web',
    'fly logs -a web',
    'fly machine list -a web',
    'fly scale show',
    'fly secrets list',
    'fly -t ci destroy-pipeline -p x',
    'fly version',
    'flyover deploy',
]


class RawPolicy(unittest.TestCase):
    def test_writes_are_blocked(self):
        for argv in BLOCKED:
            self.assertTrue(PATTERN.search(argv), argv)

    def test_reads_go_through(self):
        for argv in ALLOWED:
            self.assertFalse(PATTERN.search(argv), argv)

    def test_the_denial_names_the_fix(self):
        self.assertEqual((RULE["decision"], RULE["grant"]), ("deny", "raw-fly"))
        self.assertIn("rita plugin invoke fly", RULE["reason"])


if __name__ == "__main__":
    unittest.main()
