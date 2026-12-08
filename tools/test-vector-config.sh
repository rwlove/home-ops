#!/usr/bin/env bash
# Validate and unit-test the vector agent/aggregator configs with the image
# pinned in each HelmRelease. Needs podman. Usage: tools/test-vector-config.sh
set -euo pipefail
root=$(git rev-parse --show-toplevel)
base=$root/kubernetes/apps/observability/vector
hr=$base/agent/helmrelease.yaml
repo=$(awk '/repository: ghcr.io\/vectordotdev\/vector/{print $2; exit}' "$hr")
tag=$(awk '/tag: [0-9].*-debian/{print $2; exit}' "$hr")
image=$repo:$tag
[ -n "$repo" ] && [ -n "$tag" ] || { echo "vector image repository/tag not found in agent/helmrelease.yaml" >&2; exit 1; }
rc=0
for c in agent aggregator; do
  echo "== $c ($image)"
  name=vector-test-$c-$$
  podman run --name "$name" -v "$base/$c:/c:ro,Z" -e VECTOR_SELF_NODE_NAME=test \
    --entrypoint sh "$image" -c 'vector validate --no-environment /c/resources/vector.yaml && vector test /c/resources/vector.yaml /c/vector.test.yaml' || rc=1
  podman rm "$name" >/dev/null
done
exit $rc
