#!/usr/bin/env bash
# Run the unit tests inside a built image, without a network or write access.
set -euo pipefail

if (( $# != 1 )); then
  printf 'Usage: %s IMAGE\n' "$0" >&2
  exit 2
fi
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
docker run --rm \
  --network none \
  --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,nodev,mode=1777,size=256m \
  --cap-drop ALL \
  --security-opt no-new-privileges \
  --user 10001:10001 \
  --mount "type=bind,source=$repo/tests,target=/app/tests,readonly" \
  --mount "type=bind,source=$repo/plugin,target=/app/plugin,readonly" \
  --mount "type=bind,source=$repo/scripts,target=/app/scripts,readonly" \
  --entrypoint python \
  "$1" -m unittest discover -s tests -v
