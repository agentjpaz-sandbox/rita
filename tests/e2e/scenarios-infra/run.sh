#!/bin/sh
# Every phase-5 infra test: the shared conformance suite (in plugins/fake-infra/tests), the providers, and the deploy checks.
# No network, no cluster, no credentials: `kubectl`, `fly` and `docker` are the fakes in fakes/.
set -u
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../.." && pwd)
status=0
for dir in "$root/plugins/fake-infra/tests" "$root/plugins/k3s/tests" "$root/plugins/fly/tests" "$root/plugins/compose/tests" "$root/deploy/tests"; do
  echo "== ${dir#$root/}"
  (cd "$dir" && python3 -m unittest discover -s . -p 'test_*.py' "$@") || status=1
done
exit $status
