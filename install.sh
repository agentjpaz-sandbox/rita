#!/usr/bin/env bash
# Install a released rita: download, check its sha256, unpack, put `rita` on PATH.
#
#   curl -fsSL https://raw.githubusercontent.com/alexjpaz/rita/main/install.sh | bash             # stable
#   curl -fsSL https://raw.githubusercontent.com/alexjpaz/rita/main/install.sh | CHANNEL=beta bash # latest main
#
# On a machine: unpacks to $INSTALL_DIR/rita (default ~/.local/opt/rita) and links $BIN_DIR/rita
# (default ~/.local/bin/rita). Run it again to update. In GitHub Actions (the setup-rita action):
# unpacks under $RUNNER_TEMP and adds to $GITHUB_PATH.
# Env: CHANNEL (stable|beta), VERSION (a tag such as v0.3.0; overrides CHANNEL), REPO (owner/name, for a
# fork's releases), RITA_RELEASE_URL (a base URL holding the tarballs, for a mirror or a test).
# The repository is recorded in $INSTALL_DIR/rita/source, so `rita update` keeps installing from it.
set -euo pipefail
case "$(uname -s)-$(uname -m)" in
  Linux-x86_64) target=x86_64-unknown-linux-gnu ;;
  Linux-aarch64|Linux-arm64) target=aarch64-unknown-linux-gnu ;;
  Darwin-arm64) target=aarch64-apple-darwin ;;
  *) echo "setup-rita: no release for $(uname -s)-$(uname -m). Fix: build from source (make build)." >&2; exit 1 ;;
esac
repo="${REPO:-alexjpaz/rita}"
if [ -n "${RITA_RELEASE_URL:-}" ]; then
  # The tarball names the channel: rita-<target> (stable) or rita-beta-<target>.
  if [ "${CHANNEL:-stable}" = beta ]; then name="rita-beta-$target"; else name="rita-$target"; fi
  url="$RITA_RELEASE_URL"
elif [ -n "${VERSION:-}" ]; then
  name="rita-$target"; url="https://github.com/$repo/releases/download/$VERSION"
elif [ "${CHANNEL:-stable}" = beta ]; then
  name="rita-beta-$target"; url="https://github.com/$repo/releases/download/beta"
elif [ "${CHANNEL:-stable}" = stable ]; then
  name="rita-$target"; url="https://github.com/$repo/releases/latest/download"
else
  echo "setup-rita: channel '$CHANNEL' is not stable or beta." >&2; exit 1
fi
if [ -n "${GITHUB_PATH:-}" ]; then dest="$RUNNER_TEMP/rita-install"; else dest="${INSTALL_DIR:-$HOME/.local/opt}/rita"; fi
rm -rf "$dest"; mkdir -p "$dest"
curl -fsSL --retry 3 -o "$dest/$name.tar.gz" "$url/$name.tar.gz"
curl -fsSL --retry 3 -o "$dest/$name.tar.gz.sha256" "$url/$name.tar.gz.sha256"
(cd "$dest" && { command -v sha256sum >/dev/null && sha256sum -c "$name.tar.gz.sha256" || shasum -a 256 -c "$name.tar.gz.sha256"; } >/dev/null) \
  || { echo "setup-rita: $name.tar.gz does not match its sha256. Fix: retry; if it persists, report it." >&2; exit 1; }
tar -xzf "$dest/$name.tar.gz" -C "$dest"
rm -f "$dest/$name.tar.gz" "$dest/$name.tar.gz.sha256"
# Where this came from, for `rita update` (a mirror URL is not recorded: it is a one-off).
[ -n "${RITA_RELEASE_URL:-}" ] || echo "repo=$repo" > "$dest/source"
bin="$dest/$name/bin"; root="$dest/$name/share/rita"
version="$("$bin/rita" --version)"
echo "setup-rita: $version from $url ($target)"
if [ -n "${GITHUB_PATH:-}" ]; then
  echo "$bin" >> "$GITHUB_PATH"
  echo "RITA_SDK_PATH=$root/sdk/python" >> "$GITHUB_ENV"
  { echo "root=$root"; echo "version=$version"; } >> "$GITHUB_OUTPUT"
else
  # $dest held only the previous install, replaced above. Link the binary where a login shell looks.
  bindir="${BIN_DIR:-$HOME/.local/bin}"; mkdir -p "$bindir"
  ln -sfn "$bin/rita" "$bindir/rita"
  echo "setup-rita: linked $bindir/rita"
  case ":$PATH:" in *":$bindir:"*) ;; *) echo "setup-rita: add $bindir to PATH: export PATH=\"$bindir:\$PATH\"" ;; esac
fi
