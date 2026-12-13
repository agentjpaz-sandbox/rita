#!/usr/bin/env python3
"""share: the only file of this plugin that speaks the protocol. Logic lives in rita_share/.

What the core gives this plugin, checked against crates/core:
- `paths.get state` is `<state>/plugins/share`; the learn plugin's store is its sibling
  `<state>/plugins/learn` (read-only here), unless `[config.share] learn_store` says otherwise.
- `[config.share]`: `remote`, `base`, `deny_lists` (files of organisation identifiers),
  `forge_repo`, and either `forge_plugin` (the `forge` plugin, reached through the daemon's socket;
  `rita_command` replaces the socket with a stand-in command, for tests) or `forge_api_url` (the
  loopback-only client, whose token is the secret `forge-token`, revealed at the point of use).
- An invoke has no working directory, so `rita share` passes the checkout as `args.repo`.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import rita_sdk as rita  # noqa: E402

from rita_share import audit, finding, forge, share as share_mod  # noqa: E402


def _deny():
    return audit.DenyList.load(rita.api.config("deny_lists") or [])


def _forge():
    plugin, url, repo = rita.api.config("forge_plugin"), rita.api.config("forge_api_url"), rita.api.config("forge_repo")
    if plugin:
        if url:
            raise forge.ForgeError("forge_plugin and forge_api_url are both set. Fix: keep one of them in [config.share]")
        return forge.PluginForge(forge.via(rita.api.config("rita_command"), rita.api.path("state")), repo, plugin=str(plugin))
    if not url or not repo:
        return None
    return forge.LoopbackForge(url, repo, rita.api.reveal(rita.api.secret("forge-token")))


@rita.action("check")
def check(args):
    path = str(args.get("path", ""))
    if not os.path.isdir(path):
        raise rita.ActionError("not_found", "no such finding directory")
    problems = finding.validate(os.path.basename(path.rstrip("/")), finding.read_dir(path), deny=_deny())
    return {"ok": not problems, "problems": [m for _, m in problems]}


@rita.action("share")
def share(args):
    """Returns {"exit": code, "output": [lines]}. A refusal is a result with a non-zero exit, not a protocol error."""
    lines = []
    state = rita.api.path("state")
    learn_store = rita.api.config("learn_store") or os.path.join(os.path.dirname(state), "learn")
    repo = args.get("repo")
    if not repo or not os.path.isdir(repo):
        return {"exit": 5, "output": ["git: no checkout given. Fix: run `rita share` inside the fork's checkout, or pass --repo."]}
    dry, no_pr = bool(args.get("dry_run")), bool(args.get("no_pr"))
    try:
        proposal = share_mod.load_proposal(learn_store, args.get("from_learn"))
        client = None if (dry or no_pr) else _forge()
    except finding.Refused as e:
        return {"exit": e.code, "output": [e.message]}
    except (forge.ForgeError, rita.ApiError) as e:
        return {"exit": 6, "output": [f"forge: {e}"]}
    code = share_mod.share(
        proposal, repo, forge=client, remote=args.get("remote") or rita.api.config("remote") or "upstream",
        base=args.get("base") or rita.api.config("base") or "main", profile=args.get("profile"), slug=args.get("slug"),
        deny=_deny(), dry_run=dry, no_pr=no_pr, state=state, say=lines.append)
    return {"exit": code, "output": lines}


if __name__ == "__main__":
    rita.run()
