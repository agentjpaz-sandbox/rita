# permission-floor

A built-in `guard`: a deterministic, model-free floor under Bash tool calls. Each deny names what
to do instead.

| Rule | Denies |
| --- | --- |
| `no-verify` | `git ... --no-verify`, `git commit -n` |
| `chmod-777` | recursive `chmod 777` |
| `raw-disk` | `dd of=/dev/...`, `mkfs*` |
| `pipe-to-shell` | a `curl` or `wget` download piped into a shell |

Commands are split the way a shell would, so quoted text (`git commit -m "about --no-verify"`) is
not matched and `bash -c '...'` is seen through. Events: `pre_tool`.

A profile adds rules (a regex on the command line):

```toml
[[config.permission-floor.deny]]
id = "no-kubectl-delete"
pattern = '\bkubectl\s+delete\b'
reason = "Deleting cluster resources needs the operator."
fix = "Show the plan and ask the operator."
```

Source: `src/lib.rs`, compiled into the binary by `crates/builtins`. Test: `rita test permission-floor`.
