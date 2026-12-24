#!/usr/bin/env bash
set -euo pipefail
umask 077

if (( $# != 2 )); then
  printf 'Usage: %s REVISION NEW_OUTPUT_DIRECTORY\n' "$0" >&2
  exit 2
fi
scripts=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo=$(git -C "$scripts" rev-parse --show-toplevel)
revision=$(git -C "$repo" rev-parse --verify --end-of-options "$1^{commit}")
destination=$2
if [[ -e "$destination" || -L "$destination" ]]; then
  printf 'Output already exists: %s\n' "$destination" >&2
  exit 1
fi

stage=$(mktemp -d -- "$(dirname -- "$destination")/.release-source.XXXXXX")
trap 'rm -rf -- "$stage"' EXIT
git -C "$repo" archive --format=tar "$revision" | gzip -n > "$stage/source.tar.gz"
git -C "$repo" archive --format=tar "$revision" plugin | tar -x -C "$stage"
cp -- "$scripts/build-release-image.sh" "$scripts/rollout.sh" "$stage/"
printf '%s\n' "$revision" > "$stage/REVISION"
cat > "$stage/build-image.sh" <<'BUILD'
#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if (( $# > 1 )); then
  printf 'Usage: %s [IMAGE_TAG]\n' "$0" >&2
  exit 2
fi
sha256sum --check SHA256SUMS
revision=$(<REVISION)
image=${1:-stash-automation-sidecar:git-${revision:0:7}}
image_id=$(bash build-release-image.sh source.tar.gz "$revision" "$image")
id_file=$(mktemp .IMAGE_ID.XXXXXX)
trap 'rm -f -- "$id_file"' EXIT
printf '%s\n' "$image_id" > "$id_file"
mv -fT -- "$id_file" IMAGE_ID
printf 'Built and verified %s (%s) at %s\n' "$image" "$image_id" "$revision"
BUILD
(cd -- "$stage" && sha256sum source.tar.gz REVISION build-release-image.sh build-image.sh rollout.sh \
  plugin/stash-automation/* > SHA256SUMS)
mv -nT -- "$stage" "$destination"
if [[ -d "$stage" ]]; then
  printf 'Output already exists: %s\n' "$destination" >&2
  exit 1
fi
printf 'Packaged %s in %s\n' "$revision" "$destination"
