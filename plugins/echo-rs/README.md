# echo-rs

The example plugin for the Rust SDK (`sdk/rust`): a `guard` that runs as a warm process and
speaks the wire protocol over stdio through `rita_sdk::run_stdio`.

- `session_start`: adds the context line `echo-rs is loaded.`
- `pre_tool`: denies a Bash command that contains the configured `deny_word` (default `echo-deny`).

```toml
[plugins]
enable = ["echo-rs"]

[switches]
echo-rs = "enforce"

[config.echo-rs]
deny_word = "zebra"
```

The crate lives in `rust/` (a workspace member through the `plugins/*/rust` glob).

```sh
rita test echo-rs     # cargo test, a release build, then scenarios/*.json through the real host
```

To write a Rust plugin that is compiled into the binary instead, see `docs/plugins.md`.
