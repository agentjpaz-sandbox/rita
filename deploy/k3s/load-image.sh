#!/bin/sh
# Build the rita image from a prebuilt binary and import it into k3s' containerd. No registry.
#
#   RITA_BIN=target/release/rita ./load-image.sh docker:<container>      k3s running in a Docker container
#   RITA_BIN=target/release/rita ./load-image.sh ssh:<user@node> [...]   one or more remote nodes
#   RITA_BIN=target/release/rita ./load-image.sh local                   k3s on this machine (needs root)
#
# IMAGE (default rita:dev) names the tag; it must match the overlay's `images:` entry.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
image=${IMAGE:-rita:dev}
bin=${RITA_BIN:?set RITA_BIN to a built rita binary}
[ $# -ge 1 ] || { echo "usage: load-image.sh docker:<container> | ssh:<user@node>... | local" >&2; exit 2; }

ctx=$(mktemp -d)
trap 'rm -rf "$ctx"' EXIT
cp "$bin" "$ctx/rita"
docker build -t "$image" -f "$here/../single/Dockerfile" "$ctx"

for node in "$@"; do
  case "$node" in
    docker:*) docker save --platform linux/amd64 "$image" | docker exec -i "${node#docker:}" ctr -n k8s.io images import --platform linux/amd64 - ;;
    ssh:*)    docker save --platform linux/amd64 "$image" | ssh "${node#ssh:}" 'sudo k3s ctr -n k8s.io images import -' ;;
    local)    docker save --platform linux/amd64 "$image" | k3s ctr -n k8s.io images import - ;;
    *) echo "load-image: unknown node form: $node" >&2; exit 2 ;;
  esac
  echo "imported $image into $node"
done
