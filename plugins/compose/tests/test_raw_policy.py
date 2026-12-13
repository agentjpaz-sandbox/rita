"""The raw-docker rule in policy/raw-docker.json (the plugin layer, loaded whenever this provider is
enabled): writes are stopped and pointed at the provider's verbs, reads go through. The engine
matches the rule against each simple command (`argv`); these inputs are single commands, so Python's
`re` sees what the engine sees. The scenarios in scenarios/ run the same rule through the engine."""
import json
import pathlib
import re
import unittest

RULE = json.loads((pathlib.Path(__file__).resolve().parents[1] / "policy/raw-docker.json").read_text())["rules"][0]
PATTERN = re.compile(RULE["pattern"])

BLOCKED = [
    'docker run --rm -v /:/host alpine',
    'docker compose up -d',
    'docker compose -f deploy/single/compose.yml -p rita down',
    'docker-compose up',
    'docker exec -it web sh',
    'docker rm -f web',
    'docker container stop web',
    'docker system prune -af',
    'docker --context prod compose restart web',
    'docker volume rm data',
]
ALLOWED = [
    'docker ps -a',
    'docker compose ps',
    'docker compose -p rita logs web',
    'docker logs web',
    'docker build -t web .',
    'docker images',
    'docker inspect web',
    'docker compose config',
    'docker volume ls',
]


class RawPolicy(unittest.TestCase):
    def test_writes_are_blocked(self):
        for argv in BLOCKED:
            self.assertTrue(PATTERN.search(argv), argv)

    def test_reads_go_through(self):
        for argv in ALLOWED:
            self.assertFalse(PATTERN.search(argv), argv)

    def test_the_denial_names_the_fix(self):
        self.assertEqual((RULE["decision"], RULE["grant"]), ("deny", "raw-docker"))
        self.assertIn("rita deploy single", RULE["reason"])


if __name__ == "__main__":
    unittest.main()
