# themes

> **Beyond v1.** Name themes are a display-only layer for later. The theme files, this plugin and
> `rita theme` work and are tested, but nothing in v1 depends on them and no other output is themed.

Name themes: a vocabulary an operator picks for the parts of rita. A theme is a display layer. It
changes the labels a person reads and adds aliases a person may type; it never changes a file
name, a config key, a protocol field, a stored record or which command runs. Python 3.13,
standard library only.

Theme files live in [`themes/`](../../themes): `plain` (no theme; it also carries the project's
own name and acronym) and the ten starter themes from the RFC: `metaphysics`, `outdoors`, `space`,
`games` (video games), `comics`, `mathematics`, `science`, `medicine`, `philosophy`, `history`.

```toml
[theme]
name = "metaphysics"       # equals the file name

[terms.audit]              # a canonical name; one of the 17
word = "wyrd"              # required; [a-z][a-z0-9-]*, usable as a subcommand
label = "Wyrd"             # optional: what is shown when it differs from the word ("Flight director")
origin = "Old English"     # optional
meaning = "The web of what has been done"
acronym = "Watch Your Robots Decide"
```

## Commands and actions

```sh
rita theme list | use <name> | explain <word> | check [file...]      # add --json for machine output
```

`rita theme` (`crates/cli/src/commands/theme.rs`) invokes this plugin's actions and passes the
operator's own `local.toml` (in the config directory) as `local_file`. Enable it first:

```toml
[plugins]
enable = ["themes"]
[switches]
themes = "enforce"
```

`python3 -m rita_themes` in this directory is the same logic with paths as flags.

| Command / action | Behaviour |
| --- | --- |
| `list` | Every theme found, with its path; the active one is marked |
| `use <name>` | Validates the theme, sets `display.theme` in the operator's own local file (and no other key, in no other file; `profile.toml`, `plugin.toml` and `org.toml` are refused), prints the mapping. `use plain` turns it off |
| `explain <word>` | Canonical name, what it is, origin, meaning, acronym; the active theme first, then every other theme with that word. A canonical name prints its themed word. `explain rita` prints the project's name and both acronym readings. Exit 1 when unknown |
| `check [file...]` | Unknown table or key; a term that is not a canonical name; two canonical names on one word; a word equal to another canonical name or an existing subcommand; a word that cannot be typed. Exit 1 on any problem |
| action `render` | `{"text": "The {audit} ...", "theme"?, "machine"?, "plain"?}`: placeholders become labels |

`rita_themes/theme.py` is the whole layer: `Theme.label(canonical)` for output,
`Theme.resolve(word)` and `Theme.canonical_argv(argv)` for input, `Theme.render(template,
machine=False)` for text with the first-mention rule ("wyrd (audit)" once per text, then "wyrd").
With `machine=True` the output is canonical.

## Test

```sh
target/release/rita test themes           # 22 unit tests and 4 scenarios
tests/e2e/run.py 61-theme-display         # through the real binary and daemon
```

Every starter theme is compared row by row with the RFC tables. The e2e scenario picks a theme
with `rita theme use` and shows that the outcome of a tool call, the inspect report, the audit
rows, the command list and the files in the home directory are the same as before (one key in
`local.toml` aside), that no theme word reaches a machine-read record, and that a themed word is
not a command.

## Not done

- **Aliases and themed output are not wired into the CLI.** `rita wyrd` is not a command, and no
  `rita` output is rendered through a theme yet: the layer (`label`, `resolve`, `canonical_argv`,
  `render` with the first-mention rule) exists and is tested here, but `crates/cli/src/main.rs`
  does not call it. Today a theme changes what `rita theme explain` and `rita theme list` show.
- `RESERVED` in `theme.py` is a hand-kept list of subcommands a theme word may not take.
- Not built: per-operator agent names and `instance_name` (left untouched in the local file),
  console hover text, `--plain` as a global flag (`RITA_THEME=plain` works for `rita theme`).
- `label` is an addition to the RFC's four fields: the RFC tables have multi-word names
  ("Flight director", "Nurses' station") that cannot be subcommands, so `word` is the typeable
  form (`flight-director`) and `label` keeps the RFC's text.
- The outdoors theme's word for `instance` differs from the RFC table: the RFC's word is an
  organisation identifier that the shared tree may not carry, so it is `basecamp`.
- Only the metaphysics theme has origins and meanings, because only that table gives them.
