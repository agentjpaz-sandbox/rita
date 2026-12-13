"""One masking scheme, two languages, through the daemon: with a `mask-key` secret, the built-in
`mask` guard denies a secret in a tool input naming it by the very token the SDK's `rita_mask`
gives under that key; a secret in a tool's output and personal data in a prompt are named by token;
the guard's `text` and `leaks` actions return what the Python library returns for the same text and
scope. The core makes the tokens (`mask.tokens`), so the key, marked sign-only, is never revealed;
no value and no key reaches the audit record, and each use of the key is on it by name."""
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "sdk/python"))
from rita_mask import Masker, leaks  # noqa: E402

KEY = "e2e-" + "mask-key-value"
AWS = "AKIA" + "E2EFIXTUREKEY0AB"          # synthetic, key-shaped
EMAIL = "jane.doe@example.test"
PROFILE = '[plugins]\nenable = ["mask"]\n[switches]\nmask = "enforce"\n[dials]\nsign_only_secrets = ["mask-key"]\n'


def check(t, profile):
    t.profile(profile)
    (t.home / "secrets").mkdir(exist_ok=True)
    (t.home / "secrets/mask-key").write_text(KEY + "\n")
    t.up()
    m = Masker(KEY)
    aws = m.token("AWS_KEY", AWS)

    out = t.raw("pre_tool", {"tool_name": "Write", "tool_input": {"file_path": "app.env", "content": f"KEY={AWS}\n"}})
    assert (out["decision"], out.get("rule")) == ("deny", "secret-in-tool-input"), out
    assert aws in out["reason"] and AWS not in json.dumps(out), out
    assert "secret handle" in out["reason"], "the deny names the fix"
    assert t.raw("pre_tool", {"tool_name": "Write", "tool_input": {"file_path": "app.env", "content": "KEY=${KEY}\n"}})["decision"] == "allow"

    out = t.raw("post_tool", {"tool_name": "Read", "tool_input": {"file_path": "app.env"}, "tool_response": {"content": f"KEY={AWS}"}})
    assert any(aws in line for line in out.get("context", [])) and AWS not in json.dumps(out), out

    prompt = f"Hi Dana Whitfield, mail {EMAIL} the report"
    out = t.raw("prompt", {"prompt": prompt})
    context = " ".join(out.get("context", []))
    assert m.token("EMAIL", EMAIL) in context and m.token("PERSON", "Dana Whitfield") in context, out
    assert EMAIL not in context and "Whitfield" not in context, out

    text = f"Hi Dana Whitfield, ship {AWS} to {EMAIL} from 8.8.8.8 via 10.0.0.5"
    for args, want in (({"text": text}, m.mask(text)), ({"text": text, "scope": "session:s1"}, m.scoped("session:s1").mask(text))):
        code, res = t.rita("plugin", "invoke", "mask", "text", "--args", json.dumps(args))
        assert code == 0, res
        assert json.loads(res)["result"]["masked"] == want, (res, want)
    code, res = t.rita("plugin", "invoke", "mask", "leaks", "--args", json.dumps({"text": text}))
    assert code == 0 and json.loads(res)["result"]["kinds"] == leaks(text) == ["aws_key", "email"], res

    rows = t.audit()
    dump = json.dumps(rows)
    assert AWS not in dump and EMAIL not in dump and KEY not in dump and "Whitfield" not in dump
    assert not any(r["decision"] in ("secret_revealed", "secret_denied") for r in rows), "the guard asked for the key"
    used = {(r["rule"], r["plugin"]) for r in rows if r["decision"] == "secret_masked"}
    assert used == {("mask-key", "mask")}, rows


def run(t):
    check(t, PROFILE)


def red(t):
    # The same checks with the guard not enabled: the secret goes through.
    check(t, "")
