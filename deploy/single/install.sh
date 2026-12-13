#!/bin/sh
# Install rita on one machine.
#
#   ./install.sh                 systemd system unit (needs root)
#   ./install.sh --compose       Docker Compose (needs docker; the user must be able to run it)
#   ./install.sh --image         only build the image rita:dev; then `rita deploy single --target <t>` brings it up
#
# Either way the console ends up on 127.0.0.1:7482 only. RITA_BIN names a prebuilt binary; without it
# the script builds one with cargo from this checkout.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
mode=${1:-systemd}

bin=${RITA_BIN:-}
if [ -z "$bin" ]; then
  (cd "$root" && cargo build --release -p rita-cli)
  bin="$root/target/release/rita"
fi
[ -x "$bin" ] || { echo "install: $bin is not an executable. Fix: set RITA_BIN to a built rita binary." >&2; exit 2; }

wait_healthy() {
  i=0
  while [ $i -lt 30 ]; do
    if curl -fsS --noproxy '*' http://127.0.0.1:7482/healthz >/dev/null 2>&1; then echo "rita console: http://127.0.0.1:7482"; return 0; fi
    i=$((i + 1)); sleep 1
  done
  echo "install: the console did not answer on 127.0.0.1:7482 within 30s." >&2
  return 1
}

case "$mode" in
  --compose|--image)
    ctx=$(mktemp -d)
    trap 'rm -rf "$ctx"' EXIT
    cp "$bin" "$ctx/rita"
    docker build -t rita:dev -f "$here/Dockerfile" "$ctx"
    [ "$mode" = --image ] && { echo "built rita:dev"; exit 0; }
    docker compose -f "$here/compose.yaml" up -d
    wait_healthy
    ;;
  systemd|--systemd)
    [ "$(id -u)" = 0 ] || { echo "install: the system unit needs root. Fix: run with sudo, or use --compose." >&2; exit 2; }
    command -v systemctl >/dev/null 2>&1 || { echo "install: systemctl not found; this machine does not run systemd. Fix: use --compose." >&2; exit 2; }
    install -m 0755 "$bin" /usr/local/bin/rita
    id rita >/dev/null 2>&1 || useradd --system --home-dir /var/lib/rita --shell /usr/sbin/nologin rita
    install -d -m 0755 /etc/rita/profiles/deploy
    [ -e /etc/rita/profiles/deploy/profile.toml ] || install -m 0644 "$here/profile/profile.toml" /etc/rita/profiles/deploy/profile.toml
    [ -e /etc/rita/rita.env ] || printf 'RITA_PROFILE=deploy\n' > /etc/rita/rita.env
    install -m 0644 "$here/rita.service" "$here/rita-console.service" /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --now rita.service rita-console.service
    wait_healthy
    ;;
  *)
    echo "usage: install.sh [--compose|--image]" >&2; exit 2 ;;
esac
