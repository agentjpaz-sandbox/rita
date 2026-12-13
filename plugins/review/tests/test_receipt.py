import copy
import unittest

from rita_review import receipt, signer
from rita_review.canonical import canonical, sha256_hex
from tests.helpers import HEAD, OTHER_SEED, make_signer, trusted

DIFF_SHA = sha256_hex("diff --git a/x b/x\n")


def sealed(verdict="clean", blocking=0, s=None):
    s = s or make_signer()
    items = [{"id": "adversarial-reviewer-1", "hash": "0" * 64, "severity": "critical", "file": "src/pay.py", "line": 41, "outcome": "confirmed"}] if blocking else []
    body = receipt.build_body(
        head_sha=HEAD, diff_sha256=DIFF_SHA, lenses=["structural-reviewer", "adversarial-reviewer"], verdict=verdict,
        counts={"blocking": blocking, "advisory": 0}, items=items, key_id=signer.key_id(s.public_key()), issued_at="2026-01-02T03:04:05Z",
        repo="acme/shop", pr=7, tier="quick", engine="fake",
    )  # fmt: skip
    return receipt.seal(body, s)


class Seal(unittest.TestCase):
    def test_shape_and_exact_signed_bytes(self):
        r = sealed()
        self.assertEqual(set(r), {"body", "digest", "signature"})
        message = canonical(r["body"])
        self.assertEqual(r["digest"], sha256_hex(message))
        self.assertEqual(r["signature"]["alg"], "ed25519")
        self.assertEqual(r["signature"]["key_id"], r["body"]["key_id"])
        public, value = signer.unb64(r["signature"]["public_key"], 32), signer.unb64(r["signature"]["value"], 64)
        self.assertTrue(signer.verify(public, message, value))
        self.assertEqual(r["body"]["lenses"], ["adversarial-reviewer", "structural-reviewer"])
        self.assertEqual(r["body"]["subject"], {"head_sha": HEAD, "base_sha": "", "repo": "acme/shop", "pr": 7})

    def test_sealing_is_deterministic(self):
        self.assertEqual(sealed(), sealed())

    @unittest.skipUnless(signer.openssl_path(), "openssl is not installed")
    def test_a_standard_verifier_accepts_the_signature(self):
        r = sealed("blocking", 1)
        self.assertTrue(signer.verify_openssl(signer.unb64(r["signature"]["public_key"], 32), canonical(r["body"]), signer.unb64(r["signature"]["value"], 64)))
        self.assertEqual(receipt.verify(r, trusted(), verify_fn=signer.verify_openssl), [])

    def test_there_is_no_receipt_for_a_run_that_did_not_finish(self):
        for verdict in ("incomplete", "error", "pending", "", None):
            with self.assertRaises(receipt.ReceiptError):
                receipt.build_body(head_sha=HEAD, diff_sha256=DIFF_SHA, lenses=["x"], verdict=verdict, counts={"blocking": 0}, items=[], key_id="k", issued_at="t")

    def test_refuses_a_body_naming_another_key(self):
        body = copy.deepcopy(sealed()["body"])
        with self.assertRaisesRegex(receipt.ReceiptError, "does not name the signing key"):
            receipt.seal(body, make_signer(OTHER_SEED))

    def test_refuses_a_float_in_the_body(self):
        body = copy.deepcopy(sealed()["body"])
        body["inputs"]["cost_usd"] = 0.25
        with self.assertRaisesRegex(receipt.ReceiptError, "not canonical"):
            receipt.seal(body, make_signer())

    def test_finding_hash(self):
        f = {"file": "src/pay.py", "line": 41, "claim": "X is wrong."}
        self.assertEqual(receipt.finding_hash(f), sha256_hex("src/pay.py:41\nX is wrong."))
        self.assertEqual(receipt.finding_hash({**f, "line": 0}), sha256_hex("src/pay.py\nX is wrong."))


class Verify(unittest.TestCase):
    def test_valid(self):
        for r in (sealed(), sealed("blocking", 1)):
            self.assertEqual(receipt.verify(r, trusted()), [])
            self.assertEqual(receipt.verify(r, trusted(), expect_head_sha=HEAD, expect_diff_sha256=DIFF_SHA), [])

    def tampered(self, mutate, needle, keys=None):
        r = copy.deepcopy(sealed("blocking", 1))
        mutate(r)
        problems = receipt.verify(r, trusted() if keys is None else keys)
        self.assertTrue(any(needle in p for p in problems), problems)
        return problems

    def test_seeded_red_flipping_the_verdict(self):
        def flip(r):
            r["body"]["verdict"] = "clean"
            r["body"]["findings"]["counts"]["blocking"] = 0
            r["body"]["findings"]["items"] = []

        problems = self.tampered(flip, "signature does not verify")
        self.assertIn("digest does not match the body", problems)

    def test_seeded_red_flipping_the_verdict_and_recomputing_the_digest(self):
        def flip(r):
            r["body"]["verdict"] = "clean"
            r["body"]["findings"]["counts"]["blocking"] = 0
            r["digest"] = sha256_hex(canonical(r["body"]))

        self.assertEqual(self.tampered(flip, "signature does not verify"), ["signature does not verify"])

    def test_seeded_red_every_body_field_is_covered(self):
        edits = {
            "head": lambda r: r["body"]["subject"].update(head_sha="a" * 40),
            "diff": lambda r: r["body"].update(diff_sha256="b" * 64),
            "lenses": lambda r: r["body"]["lenses"].append("extra-reviewer"),
            "time": lambda r: r["body"].update(issued_at="2030-01-01T00:00:00Z"),
            "engine": lambda r: r["body"]["reviewer"].update(engine="child"),
            "pr": lambda r: r["body"]["subject"].update(pr=8),
            "item": lambda r: r["body"]["findings"]["items"][0].update(outcome="refuted"),
            "parent": lambda r: r["body"].update(parent="c" * 64),
        }
        for name, edit in edits.items():
            with self.subTest(field=name):
                self.tampered(edit, "signature does not verify")

    def test_seeded_red_one_bit_of_the_signature(self):
        def flip(r):
            raw = bytearray(signer.unb64(r["signature"]["value"], 64))
            raw[5] ^= 0x01
            r["signature"]["value"] = signer.b64(bytes(raw))

        self.tampered(flip, "signature does not verify")

    def test_seeded_red_wrong_key(self):
        r = sealed("blocking", 1)
        other = make_signer(OTHER_SEED)
        # Same key id, another key's bytes: the id no longer matches the key.
        problems = receipt.verify(r, {r["body"]["key_id"]: signer.b64(other.public_key())})
        self.assertEqual(problems, ["key id does not match the public key"])
        # Only another key is trusted: there is no trusted key for this receipt.
        self.assertEqual(receipt.verify(r, trusted(OTHER_SEED)), [f"no trusted key for key id {r['body']['key_id']!r}"])

    def test_seeded_red_resigned_by_an_untrusted_key(self):
        """An attacker with their own key re-signs an edited body: self-consistent, and still refused."""
        body = copy.deepcopy(sealed("blocking", 1)["body"])
        attacker = make_signer(OTHER_SEED)
        body.update(verdict="clean", key_id=signer.key_id(attacker.public_key()))
        body["findings"] = {"counts": {"blocking": 0}, "items": []}
        forged = receipt.seal(body, attacker)
        self.assertEqual(receipt.verify(forged, trust_embedded_key=True), [], "integrity only")
        self.assertTrue(any("no trusted key" in p for p in receipt.verify(forged, trusted())))
        self.assertTrue(any("no trusted key" in p for p in receipt.verify(forged)))

    def test_seeded_red_swapped_embedded_key_does_not_help(self):
        def swap(r):
            r["signature"]["public_key"] = signer.b64(make_signer(OTHER_SEED).public_key())

        r = copy.deepcopy(sealed())
        swap(r)
        self.assertEqual(receipt.verify(r, trusted()), [], "the embedded key is not what is trusted")
        self.assertEqual(receipt.verify(r, trust_embedded_key=True), ["key id does not match the public key"])

    def test_seeded_red_bound_to_another_head_or_diff(self):
        r = sealed()
        self.assertEqual(receipt.verify(r, trusted(), expect_head_sha="f" * 40), ["the receipt is for another head commit"])
        self.assertEqual(receipt.verify(r, trusted(), expect_diff_sha256="e" * 64), ["the receipt is for another diff"])

    def test_seeded_red_a_validly_signed_inconsistent_body(self):
        s = make_signer()
        body = copy.deepcopy(sealed("blocking", 1)["body"])
        body["verdict"] = "clean"  # still one blocking finding in counts
        message = canonical(body)
        forged = {"body": body, "digest": sha256_hex(message), "signature": {"alg": "ed25519", "key_id": body["key_id"], "public_key": signer.b64(s.public_key()), "value": signer.b64(s.sign(message))}}
        self.assertEqual(receipt.verify(forged, trusted()), ["body.verdict disagrees with body.findings.counts.blocking"])

    def test_malformed_receipts_are_problems_never_exceptions(self):
        good = sealed()
        junk = [None, [], "receipt", {}, {"body": []}, {"body": {}, "digest": 1, "signature": "x"}, {**good, "extra": 1}, {**good, "signature": {**good["signature"], "value": "!!"}},
                {**good, "signature": {**good["signature"], "alg": "hmac-sha256"}}, {**good, "body": {**good["body"], "issued_at": 1.5}}, {**good, "body": {**good["body"], "subject": None}}]  # fmt: skip
        for r in junk:
            with self.subTest(r=repr(r)[:60]):
                self.assertTrue(receipt.verify(r, trusted()))

    def test_a_crashing_verify_function_is_a_problem(self):
        def boom(*_):
            raise RuntimeError("backend down")

        self.assertEqual(receipt.verify(sealed(), trusted(), verify_fn=boom), ["receipt could not be checked: RuntimeError: backend down"])


if __name__ == "__main__":
    unittest.main()


class CrossLanguageVectors(unittest.TestCase):
    """tests/fixtures/receipt-vector-*.json: what a verifier in another language must accept."""

    def vectors(self):
        import json
        import os

        here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
        for name in ("receipt-vector-blocking.json", "receipt-vector-clean.json"):
            with open(os.path.join(here, name), encoding="utf-8") as fh:
                yield name, json.load(fh)

    def test_vectors_verify_and_pin_the_canonical_bytes(self):
        for name, vec in self.vectors():
            with self.subTest(name=name):
                r = vec["receipt"]
                self.assertEqual(canonical(r["body"]).decode("utf-8"), vec["canonical_body"])
                self.assertEqual(sha256_hex(vec["canonical_body"]), r["digest"])
                self.assertEqual(receipt.verify(r, {vec["key_id"]: vec["public_key"]}), [])
                self.assertEqual(receipt.seal(r["body"], make_signer()), r, "signing is deterministic: the vector reproduces")
                self.assertEqual(vec["key_id"], signer.key_id(signer.unb64(vec["public_key"], 32)))

    def test_seeded_red_a_vector_with_one_character_changed_fails(self):
        for name, vec in self.vectors():
            r = copy.deepcopy(vec["receipt"])
            r["body"]["subject"]["repo"] += " "
            self.assertIn("signature does not verify", receipt.verify(r, {vec["key_id"]: vec["public_key"]}), name)

    @unittest.skipUnless(signer.openssl_path(), "openssl is not installed")
    def test_openssl_accepts_the_vectors(self):
        for name, vec in self.vectors():
            sig = signer.unb64(vec["receipt"]["signature"]["value"], 64)
            self.assertTrue(signer.verify_openssl(signer.unb64(vec["public_key"], 32), vec["canonical_body"].encode("utf-8"), sig), name)
