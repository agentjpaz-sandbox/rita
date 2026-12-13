"""`rita share`, start to finish. No protocol here (see ../main.py) and no argv (see __main__.py).

Exit codes: 0 shared; 2 nothing to share or a malformed finding; 3 organisation content;
4 the leak audit or the deny-list; 5 git; 6 the forge (the branch stays pushed).
"""
import json
import os
import tomllib

from . import audit, finding, forge as forge_mod, gitflow


def load_proposal(learn_store, proposal_id=None):
    """One accepted proposal from the learn plugin's store (read-only). None picks the newest."""
    folder = os.path.join(learn_store, "proposals")
    proposals = []
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if name.endswith(".json"):
            path = os.path.join(folder, name)
            with open(path, encoding="utf-8") as f:
                proposals.append((os.path.getmtime(path), json.load(f)))
    if proposal_id is not None:
        match = [p for _, p in proposals if p.get("id") == proposal_id]
    else:
        match = [p for _, p in sorted(proposals, key=lambda t: (t[1].get("created", ""), t[0]))][-1:]
    if not match:
        raise finding.Refused(2, "no such accepted proposal in the learn store")
    return match[0]


def share(proposal, repo, forge=None, remote="upstream", base="main", profile=None, slug=None,
          deny=None, dry_run=False, no_pr=False, state=None, say=print):
    """Returns the exit code. `forge` is anything `forge.open_draft_pull` accepts."""
    deny = deny if deny is not None else audit.DenyList()
    try:
        fid, files = finding.build(proposal, slug=slug, profile=profile)
        profile = tomllib.loads(files["finding.toml"].decode())["observed"]["profile"]
        branch = f"findings/{profile}/{fid.split('-', 3)[3]}"
        problems = finding.validate(fid, files, deny=deny)
        if deny.hits(branch) or audit.leaks(branch):
            problems.append((4, "the branch name holds an identifier that may not be shared"))
        if problems:
            for _, message in problems:
                say(f"refused: {message}")
            codes = {code for code, _ in problems}
            return 3 if 3 in codes else 4 if 4 in codes else 2
    except finding.Refused as e:
        say(e.message)
        return e.code

    title = tomllib.loads(files["finding.toml"].decode())["finding"]["title"]
    if dry_run:
        say(f"would share findings/{fid}/ on {branch}:")
        for name in sorted(files):
            say(f"  {name} ({len(files[name])} bytes)")
        return 0

    try:
        existing = gitflow.remote_branch(repo, remote, branch)
        if existing:
            theirs = gitflow.remote_file(repo, remote, branch, f"findings/{fid}/finding.toml")
            if theirs != files["finding.toml"]:
                say(f"refused: {branch} exists on {remote} with different content; it is not overwritten")
                return 5
            sha, pushed = existing, False
        else:
            sha = gitflow.publish(repo, remote, base, branch, fid, files, finding.index_line(fid, title), title)
            pushed = True
    except gitflow.GitError as e:
        say(f"git: {e}")
        return 5
    say(f"{'pushed' if pushed else 'already pushed'}: {branch} at {sha[:12]}")

    pull = None
    if not no_pr:
        if forge is None:
            say(f"no forge configured; open a draft pull request by hand: compare {base}...{branch}")
            return 6
        try:
            pull, reused = forge_mod.open_draft_pull(
                forge, head=branch, base=base, title=f"findings: {title}", body=files["README.md"].decode())
        except forge_mod.ForgeError as e:
            say(f"forge: {e}. The branch is pushed; open a draft pull request by hand: compare {base}...{branch}")
            return 6
        say(f"draft pull request {'reused' if reused else 'opened'}: #{pull.get('number')} {pull.get('html_url', '')}")

    if state:
        os.makedirs(state, exist_ok=True)
        with open(os.path.join(state, "shares.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"schema": "share/v1", "finding": fid, "branch": branch, "commit": sha,
                                "pushed": pushed, "pull": pull.get("number") if pull else None,
                                "content_sha256": finding.content_hash({n: d for n, d in files.items() if n != "finding.toml"})},
                               sort_keys=True) + "\n")
    return 0
