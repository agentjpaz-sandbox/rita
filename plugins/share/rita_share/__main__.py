"""`python3 -m rita_share`: the one command. `rita share` is this, with paths filled in by the core."""
import argparse
import os
import sys

from . import audit, finding, forge, share as share_mod


def main(argv=None):
    p = argparse.ArgumentParser(prog="rita share", description="Share an accepted finding as a draft pull request.")
    pick = p.add_mutually_exclusive_group()
    pick.add_argument("--from-learn", metavar="ID", help="the learn proposal to share")
    pick.add_argument("--latest", action="store_true", help="share the newest accepted proposal")
    pick.add_argument("--check", metavar="DIR", help="validate one findings/<date>-<slug>/ directory and exit")
    p.add_argument("--learn-store", help="the learn plugin's store directory")
    p.add_argument("--repo", default=".", help="the operator's checkout (never modified)")
    p.add_argument("--remote", default="upstream")
    p.add_argument("--base", default="main")
    p.add_argument("--profile")
    p.add_argument("--slug")
    p.add_argument("--deny-list", action="append", default=[], metavar="FILE",
                   help="organisation identifiers that may not be shared; repeatable")
    p.add_argument("--forge-url", help="forge API base URL (the built-in client is loopback-only)")
    p.add_argument("--forge-repo", help="owner/name on the forge")
    p.add_argument("--forge-token-env", default="RITA_FORGE_TOKEN", help="name of the variable holding the token")
    p.add_argument("--state", help="where to append the share record")
    p.add_argument("--no-pr", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    deny = audit.DenyList.load(a.deny_list)
    if a.check:
        problems = finding.validate(os.path.basename(a.check.rstrip("/")), finding.read_dir(a.check), deny=deny)
        for _, message in problems:
            print(f"refused: {message}")
        return max((c for c, _ in problems), default=0)
    if not a.learn_store or not (a.from_learn or a.latest):
        p.error("give --learn-store and one of --from-learn ID or --latest")
    try:
        proposal = share_mod.load_proposal(a.learn_store, a.from_learn)
        client = None
        if a.forge_url and a.forge_repo and not a.no_pr and not a.dry_run:
            client = forge.LoopbackForge(a.forge_url, a.forge_repo, os.environ.get(a.forge_token_env, ""))
    except finding.Refused as e:
        print(e.message)
        return e.code
    except forge.ForgeError as e:
        print(f"forge: {e}")
        return 6
    return share_mod.share(proposal, a.repo, forge=client, remote=a.remote, base=a.base, profile=a.profile,
                           slug=a.slug, deny=deny, dry_run=a.dry_run, no_pr=a.no_pr, state=a.state)


if __name__ == "__main__":
    sys.exit(main())
