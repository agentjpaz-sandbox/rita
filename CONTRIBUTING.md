# Contributing

## What a machine needs

| Need | Why | Debian / Ubuntu | macOS |
|---|---|---|---|
| Rust, stable (1.85 or newer), with `rustfmt` and `clippy` | the core and the Rust plugins | `curl --proto '=https' -sSf https://sh.rustup.rs \| sh -s -- --profile minimal` | the same |
| A C toolchain (`cc`, a linker) | build scripts and bundled C (`rusqlite`, `ring`) | `sudo apt install build-essential` | `xcode-select --install` |
| Python 3.11 or newer | the Python SDK, plugins and `tools/` | `sudo apt install python3` | `brew install python` |
| `bash`, `git`, `curl` | `make`, the installer, the tests | usually present | usually present |

Rust from rustup lives in `~/.rustup` and `~/.cargo` and is not on `PATH` until you add `~/.cargo/bin` (the
installer offers to; `--no-modify-path` declines). `make setup` checks all of the above and adds
`rustfmt` and `clippy`; it installs nothing system-wide and starts nothing.

```sh
make setup      # the toolchain
make build      # the release binary
make check      # everything CI runs
```

Without a C toolchain, `cargo` fails in the build scripts (`linker 'cc' not found`), and `cargo check`
fails too, since build scripts are linked even then.

## A change

- One branch per change, `make check` green before review.
- Tests come with the change, including one that fails without it (the scaffolds' seeded-red test shows the
  pattern).
- The shared tree names no organisation: `tools/ratchets.py` refuses an organisation identifier anywhere
  outside an organisation's own module. In CI the names it looks for come from secrets
  (`RITA_ORG_DENYLIST`, `RITA_PRIVATE_WORDS`); without them it checks only a neutral planted word.

## A fork

A fork's `release.yml` publishes to the fork itself. Install from it with
`curl -fsSL https://raw.githubusercontent.com/<owner>/rita/main/install.sh | REPO=<owner>/rita CHANNEL=beta bash`,
and `rita update` stays on it.
