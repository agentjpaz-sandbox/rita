#!/usr/bin/env bash
# Checks `rita plugin new`: every scaffold must pass its own tests as generated, seeded-red case
# included. Python scaffolds run through `rita test`; Rust scaffolds are compiled as a throwaway
# crate against sdk/rust (the same source a built-in is compiled from).
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
rita="$root/target/release/rita"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
export RITA_HOME="$tmp/home" RITA_ROOT="$root" RITA_NO_AUTOSTART=1

for kind in guard router infra review channel; do
  "$rita" plugin new "$kind" "new-$kind" --dir "$tmp/plugins" >/dev/null
  "$rita" test "$tmp/plugins/new-$kind"
done

for kind in guard router gate loop; do
  "$rita" plugin new "$kind" "rs-$kind" --lang rust --dir "$tmp/rust" >/dev/null
  dir="$tmp/rust/rs-$kind"
  cat > "$dir/Cargo.toml" <<TOML
[package]
name = "rs-$kind"
version = "0.0.0"
edition = "2021"
[lib]
path = "src/lib.rs"
[dependencies]
rita-sdk = { path = "$root/sdk/rust" }
serde_json = "1"
regex = "1"
[workspace]
TOML
  (cd "$dir" && CARGO_TARGET_DIR="$root/target/scaffold" cargo test -q 2>&1 | grep -E "^test result|error|FAILED" | sed "s/^/ok    rs-$kind (rust scaffold): /")
done
echo "scaffold-check: every scaffold passes its own tests"
