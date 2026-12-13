# share

The logic behind `rita share`: one command takes an accepted learn proposal to
`findings/<date>-<slug>/` on a pushed branch `findings/<profile>/<slug>` and a draft pull request.
It cannot merge anything. Python 3.13, standard library only; on-demand tier.

```sh
rita share [--from-learn <id>] [--repo .] [--remote upstream] [--base main] [--slug s] [--no-pr] [--dry-run]
```

`rita share` (`crates/cli/src/commands/share.rs`) invokes this plugin's `share` action, prints its
output and exits with its code. With no `--from-learn` the newest accepted proposal is shared.

```toml
[plugins]
enable = ["learn", "share"]
[switches]
learn = "enforce"
share = "enforce"
[config.share]
forge_plugin = "forge"                      # enable the forge plugin too; it speaks HTTPS
forge_repo = "owner/name"
# forge_api_url = "http://127.0.0.1:8080"   # instead: the built-in client, loopback-only
deny_lists = ["/path/to/org-identifiers.txt"]
# remote = "upstream"   base = "main"
```

With `forge_plugin`, the draft pull request is opened by the `forge` plugin (Gitea or GitHub, HTTPS
through rustls; see `plugins/forge/README.md`): `rita_share/forge.py: PluginForge` sends
`forge.list_prs` and `forge.open_pr` to the daemon's socket, the request `rita plugin invoke`
sends, so each is decided and audited like any invoke and the forge's token stays with the forge
plugin. A plugin reaches another only through the daemon: with none running, share stops after the
push (exit 6) and says to start it. With `forge_api_url`, the built-in client's token is the secret
`forge-token` (`RITA_SECRET_FORGE_TOKEN`, or a file under the config directory's `secrets/`). `python3 -m rita_share` in this directory is the same logic with every
path given as a flag; the unit tests use it.

## Steps and exit codes

| Step | What happens | On failure |
| --- | --- | --- |
| Collect | Reads the proposal (`proposal/v1`, written by `plugins/learn`, read-only) and builds the four files in memory. Evidence becomes a count; session ids stay behind | 2: no such proposal, or it has no kept or forced gate decision |
| Organisation refusal | `scope = org`, or any change file, config path or evidence source under `orgs/` | 3, nothing written. No flag overrides it |
| Leak audit and deny-list | Secret and personal-reference shapes over every byte; the configurable deny-list of organisation identifiers (plain words, or `sha256:<hex>` of a token so the list names nothing) over every file and the branch name. Messages give the file and the kind, never the value | 4, nothing written |
| Branch | Temporary detached worktree from `<remote>/<base>`; only `findings/<id>/` and one index line in `findings/README.md` are added, by name. The operator's checkout, branches and index are untouched | 5 |
| Push | `git push <remote> HEAD:refs/heads/findings/<profile>/<slug>`, never forced. An existing remote branch is reused when its `finding.toml` is identical and refused when it differs | 5; on a refused push the commit is kept on a local branch of that name |
| Draft pull request | `forge.open_draft_pull(...)`: finds the open one or creates one with `draft = true` | 6; the branch stays pushed and the message names the compare range |
| Record | One `share/v1` line in `<state>/shares.jsonl` | |

The format is described in [`findings/README.md`](../../findings/README.md); `finding.validate` is
the check, used before sharing and by `--check`.

## Actions

| Action | Args | Result |
| --- | --- | --- |
| `share` | `repo` (the checkout), `from_learn`, `remote`, `base`, `slug`, `dry_run`, `no_pr` | `{"exit": code, "output": [lines]}`; a refusal is a result with its exit code |
| `check` | `path` | `{"ok", "problems"}` |

## Test

```sh
target/release/rita test share            # 32 unit tests (bare git remote, fake forge on 127.0.0.1, a stand-in forge plugin) and 3 scenarios
tests/e2e/run.py 87-share-through-forge-plugin   # the draft through the real forge plugin and daemon (fake forge)
tests/e2e/run.py 60-learn-share           # the phase 6 gate, through the real binary and daemon
```

The e2e scenario: a session of the fake agent goes through the daemon, the learn plugin records a
proposal at session end, and `rita share` alone pushes `findings/personal/<slug>` to a bare remote
and opens one draft pull request on the fake forge; the invoke and the secret reveal are audited,
the checkout is untouched, an organisation-scoped lesson exits 3 and a deny-listed identifier
exits 4 with nothing pushed. Its seeded failure removes the deny-list. The unit tests also cover a
key-shaped string, a personal hostname, a hashed deny-list entry, a deny-listed profile name, a
diverged branch, a forge that is down and idempotence.

## Stubbed, and what is left

- **Forge.** All forge traffic goes through `rita_share/forge.py: open_draft_pull(forge, head,
  base, title, body)`, with the forge plugin's client (`forge_plugin`) or the loopback-only
  `LoopbackForge` (`forge_api_url`). The forge plugin path is tested against the fake forge only
  (e2e `87`); no live Gitea or GitHub was contacted.
- **Leak audit.** `rita_share/audit.py` calls the SDK's `rita_mask.leaks(text, strict=True)`, the
  pattern table the built-in `mask` guard also compiles in; if it cannot be imported nothing is
  shared. The shape rule for `owner/repo` pairs is not built.
- The learn store is read as the sibling state directory `<state>/plugins/learn`.
- Not built: `change.patch` and `scenarios/` inside a finding (file-kind proposals carry their
  text in `candidate.json`), `--lesson <id>`, deny-lists read from mounted organisation modules
  (they are listed by hand in `[config.share] deny_lists`).
