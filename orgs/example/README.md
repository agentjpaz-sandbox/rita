# orgs/example

An organisation module: everything specific to one organisation, in one directory. `main` carries
only this example; a real organisation keeps its module on its own branch.

| File | What |
| --- | --- |
| `org.toml` | The organisation's name and defaults |
| `identifiers.txt` | Words that must never appear outside this directory (checked by `tools/ratchets.py`) |
| `profiles/<name>/` | Profiles. They are found automatically; they extend a shared profile and can only tighten it |

Use the example profile: `rita --profile example-team profile show`.
