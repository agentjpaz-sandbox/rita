"""rita_mask: every kind, the ordering rules, the switches, scopes, the shared vectors, and
seeded-red checks that show the self-test and the leak audit failing when the masker is broken."""
import hashlib
import hmac
import json
import pathlib
import sys
import unittest
from unittest import mock

SDK = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SDK))
import rita_mask  # noqa: E402
from rita_mask import Masker, audit, leaks  # noqa: E402

VECTORS = json.loads((SDK.parent.parent / "proto/mask/vectors.json").read_text())


def expand(text):
    """A vector's text with `{NAME}` replaced by its parts, joined."""
    for name, parts in VECTORS["parts"].items():
        text = text.replace("{" + name + "}", "".join(parts))
    return text

SALT = b"test-salt"
# Secret-shaped values are assembled at run time so that no scanner sees one in this file.
KEY_A = "sk-ant-" + "api03-" + "A" * 30
KEY_O = "sk-" + "proj-" + "b" * 24
GH = "ghp" + "_" + "a" * 36
SLACK = "xox" + "b-" + "1234567890-abcdef"
AWS = "AKIA" + "A" * 16
JWT = "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 12
CONN = "postgres" + "://app:pw@db.internal:5432/app"


def m(**cfg):
    return Masker(SALT, cfg)


class TokenTest(unittest.TestCase):
    def test_token_is_hmac_sha256_first_8_hex(self):
        want = hmac.new(SALT, b"EMAIL:a@b.co", hashlib.sha256).hexdigest()[:8]
        self.assertEqual(m().token("EMAIL", "  A@B.co "), f"<EMAIL:{want}>")

    def test_cross_language_vector(self):
        # Fixed vector for any other implementation: key = salt, message = kind + ":" + lower(strip(value)).
        self.assertEqual(Masker(b"rita").token("EMAIL", "User@Example.com"),
                         "<EMAIL:" + hmac.new(b"rita", b"EMAIL:user@example.com", hashlib.sha256).hexdigest()[:8] + ">")
        self.assertEqual(Masker(b"rita").token("EMAIL", "User@Example.com"), "<EMAIL:7f0f7592>")

    def test_same_value_same_token_different_salt_different_token(self):
        a, b = m().mask("mail a@b.co"), m().mask("again a@b.co")
        self.assertEqual(a.split()[-1], b.split()[-1])
        self.assertNotEqual(Masker(b"other").mask("mail a@b.co"), a)

    def test_key_is_required(self):
        for bad in (b"", "", None, 3):
            with self.assertRaises(ValueError):
                Masker(bad)
        self.assertEqual(Masker("text").token("EMAIL", "a@b.co"), Masker(b"text").token("EMAIL", "a@b.co"))

    def test_scopes_are_stable_inside_and_differ_across(self):
        base = m()
        s1, s1_again, s2 = base.scoped("session:s1"), base.scoped("session:s1"), base.scoped("session:s2")
        self.assertEqual(s1.mask("mail a@b.co"), s1_again.mask("mail a@b.co"))
        self.assertNotEqual(s1.mask("mail a@b.co"), s2.mask("mail a@b.co"))
        self.assertNotEqual(s1.mask("mail a@b.co"), base.mask("mail a@b.co"))
        derived = hmac.new(SALT, b"scope:session:s1", hashlib.sha256).digest()
        self.assertEqual(s1.token("EMAIL", "a@b.co"), Masker(derived).token("EMAIL", "a@b.co"))

    def test_empty_and_none(self):
        self.assertEqual(m().mask(None), "")
        self.assertEqual(m().mask(""), "")


class SecretTest(unittest.TestCase):
    def kind_of(self, text, **cfg):
        found = []
        out = m(**cfg).mask(text, found)
        return out, [k for k, _ in found]

    def test_each_secret_kind(self):
        cases = {
            "PRIVATE_KEY": "-----BEGIN RSA PRIVATE KEY-----\nabc\ndef\n-----END RSA PRIVATE KEY-----",
            "ANTHROPIC_KEY": KEY_A,
            "OPENAI_KEY": KEY_O,
            "GH_TOKEN": GH,
            "SLACK_TOKEN": SLACK,
            "AWS_KEY": AWS,
            "AWS_SECRET": "aws_secret_access_key = abcdEFGH1234",
            "AIRTABLE_PAT": "pat" + "A" * 14 + "." + "a" * 64,
            "AGE_KEY": "AGE-SECRET-KEY-1" + "Q" * 52,
            "PHX_TOKEN": "SFMyNTY" + ".abcDEF123.sig456",
            "JWT": JWT,
            "CONN_STRING": CONN,
        }
        for kind, value in cases.items():
            with self.subTest(kind=kind):
                out, kinds = self.kind_of(f"value: {value} end")
                self.assertEqual(kinds, [kind])
                self.assertNotIn(value, out)
                self.assertRegex(out, rf"<{kind}:[0-9a-f]{{8}}>")

    def test_order_specific_key_wins_over_generic(self):
        _, kinds = self.kind_of(KEY_A)
        self.assertEqual(kinds, ["ANTHROPIC_KEY"])
        _, kinds = self.kind_of(JWT)
        self.assertEqual(kinds, ["JWT"])
        _, kinds = self.kind_of("eyJ" + "a" * 20)
        self.assertEqual(kinds, ["JWT_HEAD"])

    def test_bearer_keeps_the_keyword_and_masks_the_value(self):
        out, kinds = self.kind_of("Authorization: Bearer abcdefghijklmnop1234")
        self.assertEqual(kinds, ["SECRET"])
        self.assertTrue(out.startswith("Authorization: Bearer <SECRET:"))
        out, _ = self.kind_of('password="correct-horse-battery"')
        self.assertTrue(out.startswith('password="<SECRET:'))

    def test_hex_40_is_kept_and_longer_is_masked(self):
        sha = "a1" * 20
        out, kinds = self.kind_of(f"commit {sha}")
        self.assertEqual((out, kinds), (f"commit {sha}", []))
        out, kinds = self.kind_of("blob " + "a1" * 32)
        self.assertEqual(kinds, ["SECRET"])
        self.assertNotIn("a1a1", out)

    def test_secrets_switch_off(self):
        out, kinds = self.kind_of(GH, secrets=False)
        self.assertEqual((out, kinds), (GH, []))


class PiiTest(unittest.TestCase):
    def test_email_phone_ssn(self):
        found = []
        out = m().mask("jane@example.com, (415) 555-0101, 123-45-6789", found)
        self.assertEqual([k for k, _ in found], ["EMAIL", "PHONE", "SSN"])
        for v in ("jane@", "555-0101", "123-45"):
            self.assertNotIn(v, out)

    def test_switches(self):
        self.assertIn("jane@example.com", m(emails=False).mask("jane@example.com"))
        self.assertIn("555-0101", m(phones=False).mask("call 415 555-0101"))
        # The SSN check has no switch.
        self.assertNotIn("123-45-6789", m(emails=False, phones=False, secrets=False).mask("ssn 123-45-6789"))

    def test_street_and_zip_keep_city_and_state(self):
        out = m().mask("Ship to 123 N Main Street, Apt 4, Springfield, IL 62704")
        self.assertRegex(out, r"<ADDR:[0-9a-f]{8}>")
        self.assertRegex(out, r"Springfield, IL <ZIP:[0-9a-f]{8}>")
        self.assertNotIn("62704", out)
        self.assertIn("62704", m(street_addresses=False).mask("Springfield, IL 62704"))

    def test_public_ip_masked_private_kept(self):
        out = m().mask("hosts 10.0.0.5 192.168.1.9 172.16.3.4 127.0.0.1 100.64.0.1 8.8.8.8")
        self.assertRegex(out, r"<IP:[0-9a-f]{8}>$")
        for ip in ("10.0.0.5", "192.168.1.9", "172.16.3.4", "127.0.0.1", "100.64.0.1"):
            self.assertIn(ip, out)
        self.assertNotIn("8.8.8.8", out)
        self.assertIn("999.1.1.1", m().mask("v 999.1.1.1"))          # not an address
        self.assertIn("8.8.8.8", m(ips="keep").mask("dns 8.8.8.8"))   # switch off

    def test_name_after_cue(self):
        out = m().mask("Hi Alice Smith, thanks")
        self.assertRegex(out, r"^Hi <PERSON:[0-9a-f]{8}>, thanks$")
        self.assertEqual(m(person_names="off").mask("Hi Alice Smith"), "Hi Alice Smith")

    def test_allow_names_and_extra_cues(self):
        self.assertEqual(m(allow_names=["Grafana"]).mask("Hello Grafana"), "Hello Grafana")
        self.assertEqual(m().mask("customer Alice"), "customer Alice")
        self.assertRegex(m(name_cues=["customer"]).mask("customer Alice"), r"^customer <PERSON:")

    def test_known_people_everywhere_with_possessive(self):
        k = Masker(SALT, {"allow_names": ["Park"]}, people=["Dana Whitfield", "Will Park", "# a comment"])
        out = k.mask("Whitfield's laptop; ask Dana Whitfield. Will it park? See Park.")
        self.assertNotIn("Whitfield", out)
        self.assertNotIn("Dana", out)
        self.assertIn("Will it park? See Park.", out)   # a common word and an allow-listed part are not lone names
        self.assertRegex(out, r"^<PERSON:[0-9a-f]{8}> laptop")
        self.assertEqual(k.token("PERSON", "Whitfield"), out.split()[0])

    def test_mask_obj_walks_values_not_keys(self):
        o = {"a@b.co": ["x a@b.co", {"n": 3, "t": GH}], "k": None}
        out = m().mask_obj(o)
        self.assertIn("a@b.co", out)
        self.assertNotIn("a@b.co", out["a@b.co"][0])
        self.assertEqual(out["a@b.co"][1]["n"], 3)
        self.assertRegex(out["a@b.co"][1]["t"], r"^<GH_TOKEN:")
        self.assertIsNone(out["k"])

    def test_masking_is_idempotent(self):
        once = m().mask(f"a@b.co {GH} 415 555-0101 Hi Alice")
        self.assertEqual(m().mask(once), once)


class LeakAuditTest(unittest.TestCase):
    def test_leaks_names_the_kinds(self):
        self.assertEqual(leaks(f"a@b.co {GH}"), ["email", "gh_token"])
        self.assertEqual(leaks(None), [])

    def test_masked_text_has_no_leaks(self):
        raw = f"a@b.co 415 555-0101 123-45-6789 {GH} {SLACK} {AWS} {JWT} {CONN} {KEY_A} {KEY_O} 4111 1111 1111 1111"
        self.assertEqual(leaks(raw), ["anthropic_key", "api_key", "aws_key", "card", "conn_string", "email", "gh_token", "jwt",
                                      "openai_key", "phone", "slack_token", "ssn"])
        self.assertEqual(leaks(m().mask(raw)), [])

    def test_seeded_red_audit_finds_a_planted_leak(self):
        clean = m().mask("mail a@b.co")
        rows = audit([clean, "raw a@b.co", clean, f"raw {AWS}"])
        self.assertEqual(rows, [{"index": 1, "kinds": ["email"]}, {"index": 3, "kinds": ["aws_key"]}])

    def test_default_level_leaves_what_masking_keeps_strict_does_not(self):
        text = "Hi Alice at 8.8.8.8 on build.example-corp.internal in /home/someone"
        self.assertEqual(leaks(text), [])
        self.assertEqual(leaks(text, strict=True), ["home_path", "hostname", "ip"])
        self.assertEqual(leaks("at 10.0.0.12", strict=True), ["ip"])

    def test_strict_level_keeps_ordinary_text(self):
        for text in ("a plain sentence about findings/README.md and tools/learned/x.md", "a" * 64,
                     "commit " + "0123456789abcdef" * 4, "see docs/status.md"):
            self.assertEqual(leaks(text, strict=True), [], text)
        self.assertEqual(leaks("k " + "Ab1" * 14, strict=True), ["long_secret"])


class SelfTestTest(unittest.TestCase):
    def test_live_masker_passes(self):
        r = m().selftest()
        self.assertTrue(r["ok"], r)

    def test_seeded_red_no_secret_patterns(self):
        no_secrets = [p for p in rita_mask.PATTERNS if p["class"] != "secret"]
        with mock.patch.object(rita_mask, "PATTERNS", no_secrets):
            r = m().selftest()
        self.assertFalse(r["ok"])
        self.assertFalse(r["checks"]["key_gone"])
        self.assertFalse(r["checks"]["two_tokens"])

    def test_seeded_red_secrets_switched_off(self):
        r = m(secrets=False).selftest()
        self.assertFalse(r["ok"])
        self.assertFalse(r["checks"]["no_leaks"])

    def test_seeded_red_emails_switched_off(self):
        r = m(emails=False).selftest()
        self.assertFalse(r["ok"])
        self.assertFalse(r["checks"]["email_gone"])

    def test_seeded_red_identity_masker(self):
        class Broken(Masker):
            def mask(self, text, found=None):
                return text or ""
        self.assertFalse(Broken(SALT).selftest()["ok"])


class TableTest(unittest.TestCase):
    """The table is the contract both engines read: only the syntax they share, only known checks."""

    def test_patterns_avoid_what_the_rust_engine_lacks(self):
        for p in rita_mask.TABLE["patterns"]:
            for banned in ("(?=", "(?!", "(?<=", "(?<!", "(?P", "\\1"):
                self.assertNotIn(banned, p["re"], p["kind"])
            self.assertIn(p["class"], ("secret", "pii", "leak"))
            self.assertIn(p.get("leak", ""), ("", "core", "strict"))
            rita_mask.check(p.get("check", ""), "x", 0, 1, "x")         # an unknown check raises

    def test_an_unknown_check_is_refused(self):
        with self.assertRaises(ValueError):
            rita_mask.check("lookbehind", "x", 0, 1, "x")


class VectorTest(unittest.TestCase):
    """proto/mask/vectors.json: the Rust guard runs the same file (plugins/mask/src/engine.rs)."""

    def test_every_vector(self):
        for v in VECTORS["vectors"]:
            with self.subTest(v["name"]):
                k = Masker(v.get("key", "rita"), v.get("config"), v.get("people", ()))
                if v.get("scope"):
                    k = k.scoped(v["scope"])
                text = expand(v["text"])
                self.assertEqual(k.mask(text), expand(v["masked"]))
                self.assertEqual([f["kind"] for f in k.scan(text)], v["kinds"])
                self.assertEqual(leaks(text), v["leaks"])
                self.assertEqual(leaks(text, strict=True), v["strict_leaks"])

    def test_seeded_red_a_changed_pattern_breaks_a_vector(self):
        broken = [dict(p, rx=rita_mask.re.compile(r"\bAKIA[A-Z0-9]{17}\b")) if p["kind"] == "AWS_KEY" else p
                  for p in rita_mask.PATTERNS]
        v = next(v for v in VECTORS["vectors"] if v["name"].startswith("another key"))
        with mock.patch.object(rita_mask, "PATTERNS", broken):
            self.assertNotEqual(Masker(v["key"]).mask(expand(v["text"])), expand(v["masked"]))


if __name__ == "__main__":
    unittest.main()
