"""Nothing organisation-specific in this plugin: no organisation,
product, person or host names, and no vendor model names in routes or tables."""
import os
import re
import unittest

from _root import ROOT

# The words themselves are private: they come from RITA_PRIVATE_WORDS (one per line; CI passes it
# as a secret) or tools/private-words.txt (present only in the private repository). The planted
# word, assembled from pieces, keeps the seeded red meaningful with no list at all.
PLANTED = "zqx" + "planted" + "org"
_words = os.environ.get("RITA_PRIVATE_WORDS", "")
_file = os.path.join(ROOT, "..", "..", "tools", "private-words.txt")  # ROOT is this plugin
if not _words and os.path.exists(_file):
    with open(_file, encoding="utf-8") as f:
        _words = f.read()
FORBIDDEN = [PLANTED] + [w.strip().lower() for w in _words.splitlines() if w.strip() and not w.startswith("#")]
MODEL_NAMES = [a + b for a, b in (("hai", "ku"), ("son", "net"), ("op", "us"), ("fa", "ble"), ("gp", "t-"), ("cod", "ex"))]
SKIP_DIRS = {"__pycache__"}


def files():
    for d, dirs, names in os.walk(ROOT):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        for n in names:
            yield os.path.join(d, n)


class NoOrgIdentifiersTest(unittest.TestCase):
    def scan(self, words, word_boundary=False):
        hits = []
        for path in files():
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read().lower()
            for w in words:
                rx = re.compile(r"\b" + re.escape(w) + r"\b") if word_boundary else re.compile(re.escape(w))
                if rx.search(text):
                    hits.append((os.path.relpath(path, os.path.dirname(ROOT)), w))
        return hits

    def test_there_are_files_to_scan(self):
        self.assertGreater(sum(1 for _ in files()), 40)

    def test_no_organisation_identifiers(self):
        self.assertEqual(self.scan(FORBIDDEN), [])

    def test_no_vendor_model_names(self):
        self.assertEqual(self.scan(MODEL_NAMES, word_boundary=True), [])

    def test_seeded_red_the_scan_finds_a_planted_identifier(self):
        import tempfile
        with tempfile.TemporaryDirectory(dir=ROOT) as d:
            with open(os.path.join(d, "planted.txt"), "w") as f:
                f.write("deploy to " + PLANTED + " with " + MODEL_NAMES[0] + "\n")
            self.assertEqual(len(self.scan(FORBIDDEN)), 1)
            self.assertEqual(len(self.scan(MODEL_NAMES, word_boundary=True)), 1)


if __name__ == "__main__":
    unittest.main()
