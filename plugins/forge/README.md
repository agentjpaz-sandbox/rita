# forge

One interface to a code forge, for every rita plugin that needs one (loop, review, gate). It is
the only forge code in the tree: one trait, one fake, two REST adapters.

Crate: `plugins/forge/rust` (`rita-forge`). Binaries: `rita-forge` (the plugin, stdio) and
`fake-forge` (a fake forge for tests in any language).

## The trait

`Forge` (`rust/src/lib.rs`):

| Area | Methods |
| --- | --- |
| Pull requests | `pr`, `list_prs`, `find_pr`, `open_pr` (draft honoured per forge), `edit_pr`, `set_draft`, `comments`, `comment` |
| Diffs | `diff` (exact bytes), `files` |
| Commit statuses | `statuses` (statuses and check runs, unified), `set_status`, `required_contexts`, `has_ci_config` |
| Branches | `branch`, `branches` |
| Reviews | `reviews`, `submit_review` |
| Merge | `merge` |

Rules the types enforce:

- A list that cannot be read to its end is an error (`partial`), never a short list.
- A merge cannot be built without the head commit it expects (`Merge::pinned`); after the forge
  answers, the pull request is read again. Accepted but not merged is `not_landed`; a 405 counts
  as merged only when the source says so.
- `set_status` succeeds only when the forge confirms creation (HTTP 201).
- A commit argument must be a hex commit id; a branch name is refused.
- Timestamps become UTC milliseconds; one without an offset is an error.
- An unknown status word is `error`, never a pass.

Errors carry a kind: `not_found`, `denied`, `partial`, `head_mismatch`, `not_landed`, `refused`,
`http`, `transport`, `decode`, `invalid`, `unsupported`.

## Implementations

| Implementation | What it is | How it is tested |
| --- | --- | --- |
| `FakeForge` | In memory, deterministic (ids count up, the clock moves one second per write), logs every call, state serialisable to a file | Directly (`tests/fake.rs`) |
| `Gitea` | REST v1, `Authorization: token`, drafts as a `Draft:` title prefix | **Only against a local stub HTTP server** (`tests/rest.rs`). No live Gitea was contacted. |
| `GitHub` | REST plus one GraphQL mutation for draft state, `Authorization: Bearer`, check runs joined into `statuses` | **Only against a local stub HTTP server.** Written from the public API documentation; no live GitHub was contacted. |

The stub tests prove which requests are sent and how answers are read. They do not prove that a
live server agrees. Run a contract pass against real servers before relying on either adapter.

The base URL and the token come from configuration; nothing is built in. The token is fetched
through a callback when a request is sent, placed only in the `Authorization` header, and never
logged or put in a URL.

HTTP: a small blocking client over `std::net` (HTTP/1.1, one connection per request), with
**HTTPS through rustls** using the `ring` crypto provider:

- The trust store is the bundled Mozilla root set (`webpki-roots`), so public GitHub and any forge
  with a publicly trusted certificate work with no setup.
- `ca_file` (config) adds the CA certificates in a PEM file, for a forge behind a private CA. A file
  that cannot be read or holds no certificate is an error, never ignored.
- An `https://` URL is never downgraded: a certificate that does not verify, or names another host,
  is a `transport` error and no request (so no token) is sent.
- A TLS peer that closes without `close_notify` is accepted only when the answer's own framing (a
  length or chunks) shows it is complete.
- `ring`, not `aws-lc-rs`: far fewer crates and no cmake, at the cost of post-quantum key exchange
  (rustls marks the ring provider deprecated for that reason; classical TLS 1.2/1.3 is unaffected).
- Every address a host name resolves to is tried in order, so a host with IPv6 and IPv4 works.

`http://` still works for a forge on loopback or inside a cluster. A caller can also pass its own
`Transport` (`Gitea::with_transport`, `GitHub::with_transport`). The TLS stack is a dependency of
this crate only, never of the core; it is why the workspace crate ceiling (`tools/ratchets.json`)
is 68.

## Fake forge behaviours

`FakeForge::script(Fault)` fires on the n-th call of an operation:

| Behaviour | Script |
| --- | --- |
| Head moves between calls | `Fault::on("pr", Effect::MoveHead{..}).after(1)` |
| Status POST answers 403 / 500 | `Effect::Fail{kind: Denied}` / `Effect::Fail{kind: Http}` on `set_status` |
| Merge answers "already merged" | `Effect::MarkMerged{..}` on `merge` |
| Merge accepted but not landed | `Effect::Fail{kind: NotLanded}` on `merge` |
| Comment listing fails on a later page | `Effect::Fail{kind: Partial}` on `comments` |
| A required context that never posts | `require(repo, branch, [..])` and post nothing |
| A second writer posts mid-run | `Effect::Comment{..}` or `Effect::Status{..}` on any operation |

`fake-forge [--state FILE]` speaks one JSON object per line on stdio (no socket):

```
{"op":"seed_pr","args":{"repo":"acme/app","pr":{"head":"feature","head_sha":"<40 hex>"}}}
{"op":"pr","args":{"repo":"acme/app","n":1}}            -> {"result":{...}}
{"op":"script","args":{"fault":{"op":"set_status","effect":{"do":"fail","kind":"denied","message":"403"}}}}
{"op":"log"}
```

Control operations: `add_repo`, `seed_pr`, `push`, `require`, `set_ci_config`, `seed_status`,
`seed_comment`, `script`, `log`. Every trait method is an operation of the same name. It also
accepts the wire form `{"v":1,"id":"1","invoke":"pr","args":{...}}`. Answers have the wire's reply shape:
`{"id","result"}` or `{"id","error":{"code","message"}}` (`id` echoed when one was sent). With `--state FILE` separate
processes share one forge: the file is read before every call and written after it (no lock, so
not safe for concurrent writers).

From an e2e scenario (Python), `tests/e2e/lib/fakeforge.py` wraps the binary:

```python
from fakeforge import FakeForge
forge = FakeForge(t.dir / "forge.json")
forge.seed_pr("acme/app", "feature", "a" * 40, diff="...", files=["src/a.py"])
t.profile('[plugins]\nenable = ["forge"]\n[switches]\nforge = "enforce"\n[config.forge]\n' + forge.config())
forge.statuses("acme/app", "a" * 40); forge.log()
```

## Plugin

Kind `skill`, on demand, no events. Actions (one per trait method): `pr`, `list_prs`, `find_pr`,
`open_pr`, `edit_pr`, `set_draft`, `diff`, `files`, `comments`, `comment`, `statuses`,
`set_status`, `required_contexts`, `has_ci_config`, `branch`, `branches`, `reviews`,
`submit_review`, `merge` (needs the grant `forge:merge`). Arguments: `repo` (`owner/name`) plus
the method's own (`n`, `sha`, `new`, `patch`, `status`, `review`, `merge`, ...).

Config (this plugin's section of the profile):

| Key | Meaning |
| --- | --- |
| `kind` | `gitea`, `github` or `fake` |
| `base_url` | Gitea: site root. GitHub: API root (enterprise: `.../api/v3`). |
| `token_secret` | Name of a secret declared in `plugin.toml`; resolved by the core |
| `timeout_s` | Per request, default 30 |
| `ca_file` | Optional. PEM file of extra CA certificates to trust (a forge behind a private CA) |
| `fake_state` | For `kind = "fake"`: the state file (created if absent, written after every call) |
| `fake_seed` | For `kind = "fake"` without `fake_state`: a state file that is read and never written |

Wire shim: `rust/src/shim.rs` is the only file that touches the wire protocol.

## Test

```
CARGO_TARGET_DIR=$PWD/target cargo test -j2 -p rita-forge
```

No network, no credentials: the REST tests bind a stub server on 127.0.0.1, and the TLS tests
(`tests/tls.rs`) a rustls stub with test certificates from `tests/fixtures/tls`. `rita test forge`
also runs `scenarios/*.json` through the core against the read-only seed
`scenarios/fixtures/forge.json` (written by `cargo run -p rita-gate --example fixtures`).

## Not done

- No live-server contract run for Gitea or GitHub (see above).
- No live TLS forge was contacted; HTTPS is proven against the local TLS stub only.
- Not in the trait: rerunning failed CI jobs, job logs, pull request commits, file contents at a
  ref, review threads (GitHub GraphQL), editing or deleting comments.
- GitHub rulesets are not read; `required_contexts` reads classic branch protection only, and
  that endpoint needs a token allowed to read protection (otherwise the call fails, it does not
  return "none").
- `find_pr` with no match answers null, and the core treats an invoke with a null result as an
  error, so over the wire it cannot say "none". Callers use `list_prs` and filter (the share
  plugin does).
- Rate-limit handling and retries: none. A failed call is an error for the caller to handle.
- The loopback HTTP face for the fake that the port brief proposes: not built; the stdio binary
  covers the same need without opening a socket.

## Organisation-specific

Nothing here names a host, owner or token. An organisation's forge address, token secret name,
ssh-to-https host map and repository allowlists belong in its own directory (for example
`orgs/<org>/forge.toml`), as this plugin's config section.
