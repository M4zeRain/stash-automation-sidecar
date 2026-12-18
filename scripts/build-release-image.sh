#!/usr/bin/env bash
set -euo pipefail
umask 077

if (( $# != 3 )); then
  printf 'Usage: %s SOURCE.tar.gz FULL_REVISION IMAGE_TAG\n' "$0" >&2
  exit 2
fi
archive=$1
revision=$2
image=$3
if [[ ! "$revision" =~ ^[0-9a-f]{40}$ ]]; then
  printf 'Expected a full Git commit SHA.\n' >&2
  exit 2
fi

archived_revision=$(git get-tar-commit-id < <(gzip -dc -- "$archive"))
if [[ "$archived_revision" != "$revision" ]]; then
  printf 'The archive revision does not match %s.\n' "$revision" >&2
  exit 1
fi

build_dir=$(mktemp -d)
trap 'rm -rf -- "$build_dir"' EXIT
tar --extract --gzip --no-same-permissions --file "$archive" --directory "$build_dir"
docker build --pull --label "org.opencontainers.image.revision=$revision" --tag "$image" "$build_dir" >&2

metadata=$(docker image inspect --format '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")
read -r image_id image_revision <<< "$metadata"
if [[ ! "$image_id" =~ ^sha256:[0-9a-f]{64}$ || "$image_revision" != "$revision" ]]; then
  printf 'The built image ID or revision label could not be verified.\n' >&2
  exit 1
fi
printf '%s\n' "$image_id"
