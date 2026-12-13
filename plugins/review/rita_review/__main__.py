"""Command line: python3 -m rita_review <run|verify-receipt|keygen|lenses> ...

The exit code is the contract (exitcodes.py): 0 clean, 10 blocking, 2 nothing to review,
3 incomplete, 4 timeouts do not fit, 5 bad request, 11 receipt invalid.
"""

from __future__ import annotations

import argparse
import json
import sys

from . import actions, exitcodes, registry, signer


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rita_review", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="review a diff and write a signed receipt")
    run.add_argument("--diff", dest="diff_path", help="unified diff file; or give --checkout with --base and --head")
    run.add_argument("--checkout")
    run.add_argument("--head", dest="head_sha", required=True)
    run.add_argument("--base", dest="base_sha", default="")
    run.add_argument("--repo", default="")
    run.add_argument("--pr", type=int)
    run.add_argument("--tier", default="quick")
    run.add_argument("--lens", dest="lenses", action="append")
    run.add_argument("--model", choices=("child", "fake"), default="child")
    run.add_argument("--key", dest="signing_key_path", required=True)
    run.add_argument("--signer", choices=("auto", "openssl", "pure-python"), default="auto")
    run.add_argument("--out", dest="out_dir")
    run.add_argument("--run-timeout", dest="run_timeout_s", type=int)
    run.add_argument("--author-session", default="")
    run.add_argument("--parent")
    ver = sub.add_parser("verify-receipt", help="check a receipt against a trusted public key")
    ver.add_argument("receipt_path")
    ver.add_argument("--public-key", help="base64 of the 32 raw bytes of the trusted key")
    ver.add_argument("--head", dest="expect_head_sha")
    ver.add_argument("--diff", dest="diff_path")
    ver.add_argument("--trust-embedded-key", action="store_true", help="integrity only: check against the key the receipt carries")
    gen = sub.add_parser("keygen", help="write a new signing key (PKCS#8 PEM, mode 0600) and print its public half")
    gen.add_argument("path")
    gen.add_argument("--signer", choices=("auto", "openssl", "pure-python"), default="auto")
    sub.add_parser("lenses", help="list the registered lenses and tiers")
    ns = parser.parse_args(argv)
    try:
        if ns.cmd == "keygen":
            public = signer.generate_key(ns.path, ns.signer)
            print(json.dumps({"key_id": signer.key_id(public), "public_key": signer.b64(public), "path": ns.path}))
            return 0
        if ns.cmd == "lenses":
            reg = registry.load()
            print(json.dumps({"lenses": {x.id: {"kind": x.kind, "mode": x.mode, "rounds": list(x.rounds), "timeout_s": x.timeout_s} for x in reg.lenses.values()}, "tiers": {t.name: list(t.lenses) for t in reg.tiers.values()}}, indent=1))
            return 0
        args = {k: v for k, v in vars(ns).items() if k != "cmd" and v not in (None, False)}
        if ns.cmd == "run":
            result = actions.run(args)
            print(json.dumps({k: result[k] for k in ("exit_code", "exit_meaning", "verdict", "complete", "error")} | {"receipt_digest": (result["receipt"] or {}).get("digest"), "receipt_path": result.get("receipt_path")}))
            return result["exit_code"]
        result = actions.verify_receipt(args)
        print(json.dumps(result))
        return result["exit_code"]
    except actions.ActionError as e:
        print(f"rita_review: {e.message}", file=sys.stderr)
        return exitcodes.BAD_REQUEST
    except signer.SignerError as e:
        print(f"rita_review: {e}", file=sys.stderr)
        return exitcodes.BAD_REQUEST


if __name__ == "__main__":
    sys.exit(main())
