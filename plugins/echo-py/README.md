# echo-py

The example plugin for the Python SDK (`sdk/python/rita_sdk.py`, standard library only): a
`guard` that runs as a warm process.

- `session_start`: adds the context line `echo-py is loaded.`
- `pre_tool`: denies a Bash command that contains the configured `deny_word` (default
  `echo-deny`) and counts the denial in its own store namespace.
- action `count`: returns `{"denied": n}` (`rita plugin invoke echo-py count`).

```toml
[plugins]
enable = ["echo-py"]

[switches]
echo-py = "enforce"

[config.echo-py]
deny_word = "zebra"
```

```sh
rita test echo-py     # tests/test_*.py with the SDK on PYTHONPATH, then scenarios/*.json
```
