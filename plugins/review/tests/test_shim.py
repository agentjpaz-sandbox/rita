"""The wire shim as the core would run it: a child process, one JSON object per line."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest

from rita_review import actions, exitcodes, signer
from rita_review.__main__ import main as cli
from tests.helpers import BASE, HEAD, TEST_SEED, fixture, trusted

PLUGIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SDK = os.path.join(PLUGIN, "..", "..", "sdk", "python")
SEEDED = fixture("seeded-defect.patch")
CLEAN = fixture("clean.patch")


class ShimCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pem = signer.seed_to_pem(TEST_SEED)
        self.key = os.path.join(self.tmp.name, "review-key.pem")
        with open(self.key, "w", encoding="ascii") as fh:
            fh.write(self.pem)
        self.metered = []
        self.revealed = []
        self.signed = []

    def talk(self, *requests, config=None, secrets=None, under_core=True):
        """Play the core to a fresh plugin process: send each request, answer its api callbacks
        (config, secrets, meter) and return the replies."""
        env = {"PATH": os.environ.get("PATH", ""), "HOME": self.tmp.name, "LANG": "C.UTF-8", "PYTHONPATH": SDK}
        if under_core:
            env["RITA_PLUGIN"] = "review"
        proc = subprocess.Popen([sys.executable, "main.py"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=PLUGIN, env=env)
        replies = []
        try:
            for request in requests:
                proc.stdin.write((request if isinstance(request, str) else json.dumps(request)) + "\n")
                proc.stdin.flush()
                while True:
                    line = proc.stdout.readline()
                    self.assertTrue(line, "the plugin exited mid-request")
                    msg = json.loads(line)
                    if "api" not in msg:
                        replies.append(msg)
                        break
                    proc.stdin.write(json.dumps(self.api(msg, config or {}, secrets or {})) + "\n")
                    proc.stdin.flush()
        finally:
            proc.stdin.close()
            proc.wait(timeout=30)
            proc.stdout.close()
            proc.stderr.close()
        return replies

    def api(self, call, config, secrets):
        verb, args = call["api"], call.get("args") or {}
        ok = lambda value: {"api_reply": call["id"], "ok": True, "value": value}  # noqa: E731
        if verb == "config.get":
            return ok(config.get(args["key"]) if "key" in args else config)
        if verb == "secrets.handle":
            return ok({"handle": "secret://" + args["name"], "available": args["name"] in secrets})
        if verb == "secrets.reveal":
            # The core refuses to reveal a sign-only key; the plugin must never ask.
            self.revealed.append(args["handle"].removeprefix("secret://"))
            return {"api_reply": call["id"], "ok": False, "error": {"code": "capability_denied", "message": "sign-only"}}
        if verb in ("secrets.sign", "secrets.public_key"):
            name = args["handle"].removeprefix("secret://")
            if name not in secrets:
                return {"api_reply": call["id"], "ok": False, "error": {"code": "not_found", "message": "no backend has it"}}
            try:
                key = signer.PurePythonSigner.from_pem(secrets[name])
            except signer.SignerError as e:
                return {"api_reply": call["id"], "ok": False, "error": {"code": "bad_request", "message": str(e)}}
            value = {"key_id": signer.key_id(key.public_key()), "public_key_hex": key.public_key().hex()}
            if verb == "secrets.sign":
                self.signed.append(name)
                value["signature_hex"] = key.sign(bytes.fromhex(args["data_hex"])).hex()
            return ok(value)
        if verb == "meter.record":
            self.metered.append(args)
            return ok({"usd": 0, "known_model": False})
        return {"api_reply": call["id"], "ok": False, "error": {"code": "unknown_verb", "message": verb}}

    def run_args(self, diff=SEEDED, **over):
        return {"diff": diff, "head_sha": HEAD, "base_sha": BASE, "repo": "acme/shop", "pr": 7, "tier": "quick", **over}

    def invoke(self, action, args, config=None, secrets=None, session="author-1"):
        config = {"model": "fake", **(config or {})}
        secrets = {"review-signing-key": self.pem} if secrets is None else secrets
        (reply,) = self.talk({"v": 1, "id": "i1", "invoke": action, "args": args, "session": session}, config=config, secrets=secrets)
        self.assertEqual(reply["id"], "i1")
        return reply


class Invoke(ShimCase):
    def test_run_then_verify_receipt(self):
        ran = self.invoke("run", self.run_args())
        self.assertEqual(set(ran), {"id", "result"})
        result = ran["result"]
        self.assertEqual((result["exit_code"], result["exit_meaning"], result["verdict"], result["complete"]), (10, "blocking findings", "blocking", True))
        self.assertEqual(result["receipt"]["body"]["subject"]["head_sha"], HEAD)
        checked = self.invoke("verify_receipt", {"receipt": result["receipt"], "public_keys": trusted(), "expect_head_sha": HEAD, "diff": SEEDED})
        self.assertEqual({k: checked["result"][k] for k in ("valid", "problems", "trusted", "verdict", "exit_code")}, {"valid": True, "problems": [], "trusted": True, "verdict": "blocking", "exit_code": 0})

    def test_the_core_signs_and_the_key_is_never_revealed(self):
        result = self.invoke("run", self.run_args(CLEAN))["result"]
        self.assertEqual((result["verdict"], result["signing_key_source"], result["signer_backend"]), ("clean", "core", "core"))
        self.assertEqual((self.revealed, self.signed), ([], ["review-signing-key"]))
        self.assertEqual(result["receipt"]["body"]["key_id"], next(iter(trusted())))

    def test_a_key_file_named_in_the_config_is_used_instead_and_nothing_is_revealed(self):
        result = self.invoke("run", self.run_args(CLEAN), config={"signing_key_path": self.key}, secrets={})["result"]
        self.assertEqual((result["verdict"], result["signing_key_source"]), ("clean", "file"))
        self.assertEqual((self.revealed, self.signed), ([], []))

    def test_seeded_red_no_key_no_review(self):
        reply = self.invoke("run", self.run_args(CLEAN), secrets={})
        self.assertEqual(reply["error"]["code"], "no_signing_key")
        self.assertIn("Fix:", reply["error"]["message"])
        self.assertEqual(self.metered, [], "no model ran")
        reply = self.invoke("run", self.run_args(CLEAN), secrets={"review-signing-key": "not a key"})
        self.assertEqual(reply["error"]["code"], "bad_request")

    def test_every_model_call_is_metered(self):
        result = self.invoke("run", self.run_args())["result"]
        self.assertEqual(result["metered_calls"], 4)
        self.assertEqual([m["purpose"] for m in self.metered], ["review:lens:structural-reviewer", "review:lens:adversarial-reviewer", "review:lens:reliability-reviewer", "review:verifier:verifier"])
        self.assertTrue(all(m["model"] == "fake-model" and m["input_tokens"] > 0 for m in self.metered))

    def test_metering_uses_the_profiles_alias_for_the_model_kind(self):
        self.invoke("run", self.run_args(CLEAN), config={"models": {"judgment": "deep", "general": "fast"}})
        self.assertEqual([m["model"] for m in self.metered], ["fast", "deep", "fast"])

    def test_seeded_red_the_caller_cannot_choose_the_key_the_model_or_the_rules(self):
        for key, value in (("signing_key_path", self.key), ("model", "fake"), ("levers", "all"), ("profile", "severity"), ("registry_path", "/tmp/x.toml"), ("signer", "pure-python"), ("anchor", "verified"), ("style_blocking", False)):
            reply = self.invoke("run", self.run_args(CLEAN, **{key: value}))
            self.assertEqual(reply["error"]["code"], "bad_request", key)
            self.assertIn(key, reply["error"]["message"])
        reply = self.invoke("run", self.run_args(fake_script={"adversarial-reviewer": [{"findings": [], "coverage": "c"}]}), config={"model": "child"})
        self.assertIn("fake_script", reply["error"]["message"])
        self.assertEqual(self.metered, [])

    def test_seeded_red_a_tampered_receipt_is_invalid(self):
        forged = self.invoke("run", self.run_args())["result"]["receipt"]
        forged["body"]["verdict"] = "clean"
        forged["body"]["findings"]["counts"]["blocking"] = 0
        checked = self.invoke("verify_receipt", {"receipt": forged, "public_keys": trusted()})["result"]
        self.assertFalse(checked["valid"])
        self.assertIsNone(checked["verdict"], "an invalid receipt reports no verdict")
        self.assertEqual(checked["exit_code"], exitcodes.RECEIPT_INVALID)
        self.assertIn("signature does not verify", checked["problems"])

    def test_trusted_keys_come_from_the_config(self):
        receipt_ = self.invoke("run", self.run_args(CLEAN))["result"]["receipt"]
        self.assertFalse(self.invoke("verify_receipt", {"receipt": receipt_})["result"]["valid"], "no trusted key")
        self.assertTrue(self.invoke("verify_receipt", {"receipt": receipt_}, config={"trusted_keys": trusted()})["result"]["valid"])
        loose = self.invoke("verify_receipt", {"receipt": receipt_, "trust_embedded_key": True})["result"]
        self.assertEqual((loose["valid"], loose["trusted"]), (True, False))

    def test_seeded_red_the_authors_session_cannot_review(self):
        reply = self.invoke("run", self.run_args(author_session="author-1", reviewer_session="author-1"))
        self.assertEqual(reply["error"]["code"], "bad_request")
        self.assertIn("fresh context", reply["error"]["message"])

    def test_an_incomplete_run_returns_no_receipt(self):
        args = self.run_args(CLEAN, fake_script={"reliability-reviewer": [None]}, out_dir=os.path.join(self.tmp.name, "out"))
        os.makedirs(args["out_dir"])
        with open(os.path.join(args["out_dir"], "receipt.json"), "w") as fh:
            fh.write("{}")  # a stale receipt from an earlier run
        result = self.invoke("run", args)["result"]
        self.assertEqual((result["exit_code"], result["complete"], result["receipt"], result["verdict"]), (3, False, None, None))
        self.assertEqual(sorted(os.listdir(args["out_dir"])), ["summary.json"], "the stale receipt is gone")

    def test_out_dir_gets_the_summary_and_the_receipt(self):
        out = os.path.join(self.tmp.name, "out")
        result = self.invoke("run", self.run_args(CLEAN, out_dir=out))["result"]
        with open(result["receipt_path"], encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), result["receipt"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli(["verify-receipt", result["receipt_path"], "--public-key", next(iter(trusted().values())), "--head", HEAD]), 0)

    def test_the_operators_receipts_dir_gets_every_signed_receipt(self):
        filed = os.path.join(self.tmp.name, "receipts")
        result = self.invoke("run", self.run_args(CLEAN), config={"receipts_dir": filed})["result"]
        self.assertEqual(result["receipt_filed"], os.path.join(filed, result["receipt"]["digest"] + ".json"))
        with open(result["receipt_filed"], encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), result["receipt"])
        # An incomplete run signs nothing and files nothing.
        self.invoke("run", self.run_args(CLEAN, fake_script={"reliability-reviewer": [None]}), config={"receipts_dir": filed})
        self.assertEqual(os.listdir(filed), [result["receipt"]["digest"] + ".json"])

    def test_seeded_red_the_caller_cannot_choose_where_receipts_are_filed(self):
        reply = self.invoke("run", self.run_args(CLEAN, receipts_dir=os.path.join(self.tmp.name, "mine")))
        self.assertEqual(reply["error"]["code"], "bad_request")
        self.assertIn("receipts_dir cannot be set by the caller", reply["error"]["message"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "mine")))

    def test_errors(self):
        replies = self.talk(
            {"v": 1, "id": "a", "invoke": "merge", "args": {}},
            {"v": 2, "id": "b", "invoke": "run", "args": {}},
            "this is not json",
            {"v": 1, "id": "f", "invoke": "run", "args": {"head_sha": HEAD}},
            {"v": 1, "id": "g", "invoke": "verify_receipt", "args": {}},
            {"v": 1, "id": "h", "event": "pre_tool", "input": {"tool_name": "Bash"}},
            {"v": 1, "id": "i", "invoke": "run", "args": self.run_args(head_sha="feature-branch")},
            config={"model": "fake"},
            secrets={"review-signing-key": self.pem},
        )
        codes = [(r.get("id"), (r.get("error") or {}).get("code")) for r in replies]
        self.assertEqual(codes, [("a", "unknown_action"), ("b", "unsupported_version"), (None, "bad_request"), ("f", "bad_request"), ("g", "bad_request"), ("h", None), ("i", "bad_request")])
        self.assertEqual(replies[5], {"id": "h"}, "an event gets the no-opinion reply")

    def test_run_by_hand_the_arguments_are_enough(self):
        """With no core on the other end (RITA_PLUGIN unset) a key path in the arguments works."""
        request = {"v": 1, "id": "i1", "invoke": "run", "args": self.run_args(CLEAN, model="fake", signing_key_path=self.key)}
        (reply,) = self.talk(request, under_core=False)
        self.assertEqual((reply["result"]["verdict"], reply["result"]["signing_key_source"]), ("clean", "file"))


class Manifest(unittest.TestCase):
    def test_manifest_matches_the_shim(self):
        with open(os.path.join(PLUGIN, "plugin.toml"), "rb") as fh:
            manifest = tomllib.load(fh)
        self.assertEqual(manifest["plugin"]["name"], os.path.basename(PLUGIN))
        self.assertEqual(manifest["plugin"]["kinds"], ["review"])
        self.assertEqual(manifest["plugin"]["protocol"], 1)
        self.assertEqual(tuple(manifest["actions"]), actions.ACTIONS)
        self.assertEqual(manifest["run"]["command"], ["python3", "main.py"])
        self.assertTrue(os.access(os.path.join(PLUGIN, "main.py"), os.X_OK))

    def test_schemas_are_json_and_org_neutral(self):
        for name in ("review-finding.v1.schema.json", "receipt.v1.schema.json"):
            with open(os.path.join(PLUGIN, "schema", name), encoding="utf-8") as fh:
                schema = json.load(fh)
            self.assertTrue(schema["$id"].startswith("urn:rita:schema:"))


class CommandLine(ShimCase):
    def run_cli(self, *argv):
        done = subprocess.run([sys.executable, "-m", "rita_review", *argv], capture_output=True, text=True, cwd=PLUGIN, timeout=60, check=False)
        return done.returncode, done.stdout, done.stderr

    def test_exit_codes(self):
        seeded, clean, out = (os.path.join(self.tmp.name, n) for n in ("seeded.patch", "clean.patch", "out"))
        for path, text in ((seeded, SEEDED), (clean, CLEAN)):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
        base = ["--head", HEAD, "--model", "fake", "--key", self.key, "--out", out]
        self.assertEqual(self.run_cli("run", "--diff", seeded, *base)[0], exitcodes.BLOCKING)
        receipt_path = os.path.join(out, "receipt.json")
        pub = next(iter(trusted().values()))
        self.assertEqual(self.run_cli("verify-receipt", receipt_path, "--public-key", pub, "--head", HEAD, "--diff", seeded)[0], 0)
        self.assertEqual(self.run_cli("verify-receipt", receipt_path, "--public-key", pub, "--diff", clean)[0], exitcodes.RECEIPT_INVALID)
        self.assertEqual(self.run_cli("verify-receipt", receipt_path)[0], exitcodes.RECEIPT_INVALID)
        self.assertEqual(self.run_cli("run", "--diff", clean, *base)[0], exitcodes.CLEAN)
        self.assertEqual(self.run_cli("run", "--diff", clean, *base, "--run-timeout", "5")[0], exitcodes.TIMEOUTS_DO_NOT_FIT)
        self.assertEqual(self.run_cli("run", "--diff", clean, *base, "--lens", "ghost-reviewer")[0], exitcodes.BAD_REQUEST)
        empty = os.path.join(self.tmp.name, "empty.patch")
        open(empty, "w").close()
        self.assertEqual(self.run_cli("run", "--diff", empty, *base)[0], exitcodes.NOTHING_TO_REVIEW)
        with open(receipt_path, "w") as fh:
            fh.write("{not json")
        self.assertEqual(self.run_cli("verify-receipt", receipt_path, "--public-key", pub)[0], exitcodes.RECEIPT_INVALID)

    def test_keygen_then_sign_with_each_backend(self):
        backends = ["pure-python"] + (["openssl"] if signer.openssl_path() else [])
        for backend in backends:
            with self.subTest(backend=backend):
                key = os.path.join(self.tmp.name, f"{backend}.pem")
                code, out, _ = self.run_cli("keygen", key, "--signer", backend)
                self.assertEqual(code, 0)
                made = json.loads(out)
                result = actions.run({"diff": CLEAN, "head_sha": HEAD, "model": "fake", "signing_key_path": key, "signer": backend})
                self.assertEqual(result["signer_backend"], backend)
                self.assertEqual(result["receipt"]["body"]["key_id"], made["key_id"])
                checked = actions.verify_receipt({"receipt": result["receipt"], "public_key": made["public_key"]})
                self.assertEqual((checked["valid"], checked["trusted"]), (True, True))
                self.assertEqual(self.run_cli("keygen", key)[0], exitcodes.BAD_REQUEST, "never overwrites a key")

    def test_diff_from_a_checkout(self):
        repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(repo)
        env = {"PATH": os.environ.get("PATH", ""), "HOME": self.tmp.name, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}

        def git(*argv):
            return subprocess.run(["git", "-C", repo, *argv], capture_output=True, text=True, env=env, check=True).stdout.strip()

        git("init", "-q")
        with open(os.path.join(repo, "app.py"), "w") as fh:
            fh.write("def load(path):\n    return open(path).read()\n")
        git("add", "."), git("commit", "-q", "-m", "base")
        base = git("rev-parse", "HEAD")
        with open(os.path.join(repo, "app.py"), "a") as fh:
            fh.write("\n\ndef run(expr):\n    return eval(expr)\n")
        git("commit", "-q", "-am", "head")
        head = git("rev-parse", "HEAD")
        result = actions.run({"checkout": repo, "base_sha": base, "head_sha": head, "model": "fake", "signing_key_path": self.key})
        self.assertEqual((result["verdict"], result["receipt"]["body"]["subject"]["head_sha"]), ("blocking", head))
        self.assertEqual(result["receipt"]["body"]["diff_sha256"], actions.sha256_hex(actions.git_diff(repo, base, head)))
        with self.assertRaises(actions.ActionError):
            actions.run({"checkout": repo, "base_sha": "main", "head_sha": head, "model": "fake", "signing_key_path": self.key})


if __name__ == "__main__":
    unittest.main()
