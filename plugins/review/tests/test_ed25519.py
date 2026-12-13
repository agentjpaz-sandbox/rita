"""RFC 8032 section 7.1 vectors for the pure-Python fallback, and a cross-check against OpenSSL."""

import os
import tempfile
import unittest

from rita_review import ed25519_ref, signer

# (secret seed, public key, message, signature), all hex: RFC 8032 section 7.1, TEST 1, 2, 3 and SHA(abc).
VECTORS = [
    (
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
        "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    ),
    (
        "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
        "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
        "af82",
        "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
        "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a",
    ),
    (
        "833fe62409237b9d62ec77587520911e9a759cec1d19755b7da901b96dca3d42",
        "ec172b93ad5e563bf4932c70e1245034c35467ef2efd4d64ebf819683467e2bf",
        "ddaf35a193617abacc417349ae20413112e6fa4e89a97ea20a9eeee64b55d39a"
        "2192992a274fc1a836ba3c23a3feebbd454d4423643ce80e2a9ac94fa54ca49f",
        "dc2a4459e7369633a52b1bf277839a00201009a3efbf3ecb69bea2186c26b589"
        "09351fc9ac90b3ecfdfbc7c66431e0303dca179c138ac17ad9bef1177331a704",
    ),
]


class Rfc8032(unittest.TestCase):
    def test_vectors(self):
        for seed, pub, msg, sig in VECTORS:
            with self.subTest(pub=pub[:8]):
                seed_b, pub_b, msg_b, sig_b = (bytes.fromhex(x) for x in (seed, pub, msg, sig))
                self.assertEqual(ed25519_ref.public_key(seed_b), pub_b)
                self.assertEqual(ed25519_ref.sign(seed_b, msg_b), sig_b)
                self.assertTrue(ed25519_ref.verify(pub_b, msg_b, sig_b))

    def test_seeded_red_every_altered_input_fails(self):
        seed, pub, msg, sig = (bytes.fromhex(x) for x in VECTORS[2])
        self.assertFalse(ed25519_ref.verify(pub, msg + b"\x00", sig))
        self.assertFalse(ed25519_ref.verify(pub, msg, bytes([sig[0] ^ 1]) + sig[1:]))
        self.assertFalse(ed25519_ref.verify(pub, msg, sig[:-1] + bytes([sig[-1] ^ 1])))
        other = bytes.fromhex(VECTORS[0][1])
        self.assertFalse(ed25519_ref.verify(other, msg, sig))

    def test_malformed_input_is_false_not_an_exception(self):
        _, pub, msg, sig = (bytes.fromhex(x) for x in VECTORS[1])
        self.assertFalse(ed25519_ref.verify(pub[:31], msg, sig))
        self.assertFalse(ed25519_ref.verify(pub, msg, sig[:63]))
        self.assertFalse(ed25519_ref.verify(b"\xff" * 32, msg, sig))
        self.assertFalse(ed25519_ref.verify(pub, msg, b""))

    def test_non_canonical_s_is_refused(self):
        _, pub, msg, sig = (bytes.fromhex(x) for x in VECTORS[1])
        s = int.from_bytes(sig[32:], "little") + ed25519_ref.L
        self.assertFalse(ed25519_ref.verify(pub, msg, sig[:32] + s.to_bytes(32, "little")))


class KeyFiles(unittest.TestCase):
    def test_pem_round_trip(self):
        seed = bytes.fromhex(VECTORS[0][0])
        self.assertEqual(signer.pem_to_seed(signer.seed_to_pem(seed)), seed)

    def test_bad_pem_is_refused(self):
        with self.assertRaises(signer.SignerError):
            signer.pem_to_seed("not a key")
        with self.assertRaises(signer.SignerError):
            signer.pem_to_seed("-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n")

    def test_key_id_and_base64(self):
        pub = bytes.fromhex(VECTORS[0][1])
        self.assertRegex(signer.key_id(pub), r"^ed25519:[0-9a-f]{16}$")
        self.assertEqual(signer.unb64(signer.b64(pub), 32), pub)
        self.assertIsNone(signer.unb64(signer.b64(pub), 64))
        self.assertIsNone(signer.unb64("not base64!!", 32))
        self.assertIsNone(signer.unb64(None, 32))

    def test_generate_refuses_to_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "k.pem")
            signer.generate_key(path, backend="pure-python")
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            with self.assertRaises(signer.SignerError):
                signer.generate_key(path, backend="pure-python")


@unittest.skipUnless(signer.openssl_path(), "openssl is not installed")
class AgainstOpenSSL(unittest.TestCase):
    """The two implementations must be interchangeable in both directions."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _key(self, seed_hex):
        path = os.path.join(self.tmp.name, f"key-{seed_hex[:8]}.pem")
        with open(path, "w", encoding="ascii") as fh:
            fh.write(signer.seed_to_pem(bytes.fromhex(seed_hex)))
        return path

    def test_openssl_signer_matches_the_rfc_vectors(self):
        for seed, pub, msg, sig in VECTORS:
            s = signer.OpenSSLSigner(self._key(seed))
            self.assertEqual(s.public_key().hex(), pub)
            if not msg:  # openssl pkeyutl cannot sign the empty message of TEST 1; the signer says so
                with self.assertRaises(signer.SignerError):
                    s.sign(b"")
                continue
            self.assertEqual(s.sign(bytes.fromhex(msg)).hex(), sig)
            self.assertTrue(signer.verify_openssl(bytes.fromhex(pub), bytes.fromhex(msg), bytes.fromhex(sig)))

    def test_pure_python_signature_verifies_with_openssl(self):
        seed = os.urandom(32)
        s = signer.PurePythonSigner(seed)
        msg = b'{"a":1}'
        sig = s.sign(msg)
        self.assertTrue(signer.verify_openssl(s.public_key(), msg, sig))
        self.assertFalse(signer.verify_openssl(s.public_key(), msg + b" ", sig))

    def test_openssl_key_and_signature_verify_in_pure_python(self):
        path = os.path.join(self.tmp.name, "gen.pem")
        pub = signer.generate_key(path, backend="openssl")
        s = signer.load_signer(path, backend="openssl")
        msg = b"receipt body"
        sig = s.sign(msg)
        self.assertTrue(ed25519_ref.verify(pub, msg, sig))
        self.assertFalse(ed25519_ref.verify(pub, b"receipt b0dy", sig))
        # The fallback reads the same key file and signs the same bytes.
        self.assertEqual(signer.load_signer(path, backend="pure-python").sign(msg), sig)

    def test_openssl_refuses_a_missing_key(self):
        with self.assertRaises(signer.SignerError):
            signer.OpenSSLSigner(os.path.join(self.tmp.name, "absent.pem"))


if __name__ == "__main__":
    unittest.main()
