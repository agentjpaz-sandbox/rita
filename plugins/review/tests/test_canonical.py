import unittest

from rita_review.canonical import CanonicalError, canonical, sha256_hex


class Canonical(unittest.TestCase):
    def test_vectors(self):
        """Fixed bytes a verifier in another language must reproduce (README, "Canonical JSON")."""
        cases = [
            ({"b": 1, "a": [True, None, "x"]}, b'{"a":[true,null,"x"],"b":1}'),
            ({"z": {"b": 2, "a": 1}, "A": 0, "a": -5}, b'{"A":0,"a":-5,"z":{"a":1,"b":2}}'),
            ({"k": "café ✓"}, '{"k":"café ✓"}'.encode("utf-8")),
            ({"k": 'q"b\\s/'}, b'{"k":"q\\"b\\\\s/"}'),
            ({"k": "\n\r\t\b\f\x01\x1f\x7f"}, b'{"k":"\\n\\r\\t\\b\\f\\u0001\\u001f\x7f"}'),
            ({"é": 1, "e": 2, "\U0001f600": 3, "￿": 4}, '{"e":2,"é":1,"￿":4,"\U0001f600":3}'.encode("utf-8")),
            ({"n": 12345678901234567890}, b'{"n":12345678901234567890}'),
            ([], b"[]"),
            ({}, b"{}"),
        ]
        for value, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(canonical(value), expected)

    def test_sha256_of_a_vector(self):
        self.assertEqual(sha256_hex(canonical({"b": 1, "a": [True, None, "x"]})), sha256_hex(b'{"a":[true,null,"x"],"b":1}'))
        self.assertEqual(sha256_hex(b""), "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")

    def test_seeded_red_floats_and_non_json_are_refused(self):
        for bad in ({"cost": 0.5}, {"x": float("nan")}, {1: "a"}, {"x": b"bytes"}, {"x": {1, 2}}, {"x": "\ud800"}):
            with self.subTest(bad=repr(bad)), self.assertRaises(CanonicalError):
                canonical(bad)

    def test_key_order_does_not_depend_on_insertion(self):
        self.assertEqual(canonical({"a": 1, "b": 2}), canonical({"b": 2, "a": 1}))


if __name__ == "__main__":
    unittest.main()
