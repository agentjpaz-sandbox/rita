# gitguard

A built-in `guard` that protects shared git history. Events: `pre_tool`.

| Rule | Denies |
| --- | --- |
| `force-push` | a forced push (`--force`, `-f`, `--force-with-lease`, `+refspec`, `--mirror`) or a branch delete that targets a protected branch; a forced push whose target cannot be told |
| `commit-on-protected` | `git commit` while a protected branch is checked out, when the profile turns it on |

```toml
[config.gitguard]
protected_branches = ["main", "master"]   # the default
force_push = "protected"                  # or "all" to deny every force-push
no_commit_on_protected = true             # default false
```

The current branch is read with `git` in the command's directory (the call's `cwd`, then any `cd`
or `git -C`). Quoted text is not matched; `bash -c '...'` is seen through.

Source: `src/lib.rs`, compiled into the binary by `crates/builtins`. Test: `rita test gitguard`.
