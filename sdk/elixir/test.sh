#!/bin/sh
# The Elixir SDK's tests and its run of the shared conformance suite (`make conformance` calls this).
# Without Elixir this is a skip: not a pass and not a failure, so a machine without the toolchain
# stays green. RITA_REQUIRE_ELIXIR=1 (set where the toolchain exists) turns the skip into a failure.
here="$(cd "$(dirname "$0")" && pwd)" || exit 1
if ! command -v elixir >/dev/null 2>&1 || ! command -v mix >/dev/null 2>&1; then
  if [ "${RITA_REQUIRE_ELIXIR:-0}" = "1" ]; then
    echo "FAIL sdk/elixir: elixir is required here but not installed" >&2
    exit 1
  fi
  echo "SKIP sdk/elixir: elixir not installed, so its tests and conformance run did not happen (see sdk/elixir/README.md)"
  exit 0
fi
cd "$here" || exit 1
mix test "$@" </dev/null || exit 1
runner="$here/../../proto/conformance/run.py"
if [ -f "$runner" ]; then
  python3 "$runner" --name elixir -- "$here/bin/conformance-plugin" || exit 1
fi
