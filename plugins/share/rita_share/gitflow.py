"""Git for `rita share`: a branch built in a temporary worktree from the upstream default branch.

The operator's checkout is never touched: no checkout, no local branch, no stash. Paths are added
by name, never `-A`. The push is never forced. The worktree is removed on success and on failure.
"""
import os
import shutil
import subprocess
import tempfile


class GitError(Exception):
    pass


def git(repo, *args, check=True):
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise GitError(f"git {args[0]} failed")
    return proc


def remote_branch(repo, remote, branch):
    """The sha of `branch` on the remote, or None."""
    out = git(repo, "ls-remote", "--heads", remote, f"refs/heads/{branch}").stdout.split()
    return out[0] if out else None


def remote_file(repo, remote, branch, path):
    """The bytes of `path` on the remote branch, or None when it is not there."""
    git(repo, "fetch", "--quiet", remote, f"refs/heads/{branch}")
    proc = subprocess.run(["git", "-C", repo, "show", f"FETCH_HEAD:{path}"], capture_output=True)
    return proc.stdout if proc.returncode == 0 else None


def publish(repo, remote, base, branch, finding_id, files, index_line, title):
    """Commit `files` as findings/<finding_id>/ plus one index line on top of <remote>/<base>; push `branch`.

    Returns the pushed commit sha. Raises GitError with a message that is safe to print.
    """
    git(repo, "fetch", "--quiet", remote, f"refs/heads/{base}")
    base_sha = git(repo, "rev-parse", "FETCH_HEAD").stdout.strip()
    tmp = tempfile.mkdtemp(prefix="rita-share-")
    tree = os.path.join(tmp, "tree")
    try:
        git(repo, "worktree", "add", "--quiet", "--detach", tree, base_sha)
        folder = os.path.join(tree, "findings", finding_id)
        if os.path.exists(folder):
            raise GitError(f"findings/{finding_id} already exists upstream")
        os.makedirs(folder)
        for name, data in files.items():
            with open(os.path.join(folder, name), "wb") as f:
                f.write(data)
        index = os.path.join(tree, "findings", "README.md")
        text = ""
        if os.path.exists(index):
            with open(index, encoding="utf-8") as f:
                text = f.read()
        else:
            text = "# Findings\n\nOne line per entry.\n\n"
        if index_line not in text.splitlines():
            text = text.rstrip("\n") + "\n" + index_line + "\n"
        with open(index, "w", encoding="utf-8") as f:
            f.write(text)
        git(tree, "add", "--", f"findings/{finding_id}", "findings/README.md")
        if git(tree, "diff", "--cached", "--quiet", check=False).returncode == 0:
            raise GitError("nothing to commit")
        git(tree, "commit", "--quiet", "-m", f"findings: {title}")
        sha = git(tree, "rev-parse", "HEAD").stdout.strip()
        if git(tree, "push", "--quiet", remote, f"HEAD:refs/heads/{branch}", check=False).returncode != 0:
            git(repo, "branch", "--no-track", branch, sha, check=False)
            raise GitError(f"the push was refused; the commit is kept on the local branch {branch}")
        return sha
    finally:
        git(repo, "worktree", "remove", "--force", tree, check=False)
        shutil.rmtree(tmp, ignore_errors=True)
        git(repo, "worktree", "prune", check=False)
