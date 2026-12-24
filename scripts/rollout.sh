#!/usr/bin/env bash
# Replace only the image of a running sidecar, or return to the previous one.
set -euo pipefail
umask 077

kit=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cd -- "$kit"
config=${XDG_CONFIG_HOME:-$HOME/.config}/stash-automation-rollout.conf
if [[ -f "$config" ]]; then
  # shellcheck source=/dev/null
  source "$config"
fi
container=${ROLLOUT_CONTAINER:-stash-automation}
wait_seconds=${ROLLOUT_WAIT_SECONDS:-900}
log_dir=${ROLLOUT_LOG_DIR:-/var/tmp/stash-automation-rollouts}
log_group=${ROLLOUT_LOG_GROUP:-}
overlay=$kit/compose.stash-automation.yml

fail() { printf '%s\n' "$*" >&2; exit 1; }
inspect() { docker container inspect --format "$1" "$container"; }
label() { inspect "{{index .Config.Labels \"$1\"}}"; }
maintenance() { docker exec "$container" python -m subtitle_maintenance "$@"; }
image_id() { docker image inspect --format '{{.Id}}' "$1"; }

usage() {
  cat >&2 <<'USAGE'
Usage: bash rollout.sh ACTION
  check                build the image and verify the rollout without applying it
  apply                run check, then replace the running sidecar image
  status               show the running revision, health, and subtitle state
  rollback             return to the image that was running before apply
  subtitles ARGS...    run subtitle_maintenance in the running sidecar
  directories ARGS...  run directory_reports in the running sidecar
USAGE
  exit 2
}

# Remember the running deployment so rollback works even if the new container fails.
save_previous() {
  local record=(
    "$(label org.opencontainers.image.revision)" "$(inspect '{{.Config.Image}}')" "$(inspect '{{.Image}}')"
    "$(label com.docker.compose.project)" "$(label com.docker.compose.project.working_dir)"
    "$(label com.docker.compose.service)" "$(label com.docker.compose.project.config_files)"
    "$(label com.docker.compose.project.environment_file)"
  )
  printf '%s\n' "${record[@]}" > PREVIOUS.tmp
  mv -f -- PREVIOUS.tmp PREVIOUS
}

load_previous() {
  local record files env_files file
  [[ -f PREVIOUS ]] || fail 'This kit has no record of an earlier deployment.'
  mapfile -t record < PREVIOUS
  previous_revision=${record[0]} previous_image=${record[1]} previous_id=${record[2]} service=${record[5]}
  IFS=, read -r -a files <<< "${record[6]}"
  IFS=, read -r -a env_files <<< "${record[7]:-}"
  compose=(docker compose --project-name "${record[3]}" --project-directory "${record[4]}")
  for file in "${env_files[@]}"; do compose+=(--env-file "$file"); done
  before=("${compose[@]}")
  for file in "${files[@]}"; do before+=(-f "$file"); done
  previous_overlay=${files[-1]}
  choose_installed "${record[4]}" "${files[@]}"
  unset 'files[-1]'
  after=("${compose[@]}")
  for file in "${files[@]}"; do after+=(-f "$file"); done
  deploy=("${after[@]}" -f "$installed")
  after+=(-f "$overlay")
}

# Keep the sidecar's image in the project directory, where a plain "docker compose up" finds it.
# Arguments: project directory, then the Compose files in use.
choose_installed() {
  local directory=$1 main=$2 last=${*: -1} name existing
  if [[ "$(dirname -- "$last")" -ef "$directory" ]]; then
    installed=$last
    return
  fi
  installed=$overlay
  name=$(basename -- "$main")
  (( $# == 3 )) && [[ "$(dirname -- "$main")" -ef "$directory" ]] || return 0
  [[ "$name" =~ ^(docker-)?compose\.ya?ml$ ]] || return 0
  for existing in "$directory"/{docker-,}compose.override.{yml,yaml}; do
    if [[ -e "$existing" ]]; then
      kept_reason="$existing already exists"
      return
    fi
  done
  if [[ ! -w "$directory" ]]; then
    kept_reason="you cannot write to $directory"
    return
  fi
  installed=$directory/${name%.*}.override.${name##*.}
}

explain_installed() {
  if [[ "$installed" != "$overlay" ]]; then
    [[ ! -e "$installed" || -w "$installed" ]] || fail "You cannot write to $installed."
    printf 'The rollout will set the sidecar image in %s.\n' "$installed"
  elif [[ -n "${kept_reason:-}" ]]; then
    printf 'The sidecar image stays in %s, because %s.\n' "$installed" "$kept_reason"
    printf 'Starting the stack without that file can bring back an older sidecar.\n'
  fi
}

install_overlay() {
  [[ "$installed" != "$overlay" ]] || return 0
  rm -f -- INSTALLED.before
  [[ ! -e "$installed" ]] || cp -- "$installed" INSTALLED.before
  installing=1
  cat -- "$overlay" > "$installed"
}

# Leave the project as it was when the new container never started. A trap calls this.
# shellcheck disable=SC2317
undo_install() {
  [[ -n "${installing:-}" ]] || return 0
  [[ "$(label org.opencontainers.image.revision 2>/dev/null)" != "$revision" ]] || return 0
  if [[ -f INSTALLED.before ]]; then
    cat -- INSTALLED.before > "$installed"
  else
    rm -f -- "$installed"
  fi
  printf 'Restored the earlier Compose configuration.\n' >&2
}

# Arguments: source file, target file, old image, new image.
swap_image() {
  python3 - "$@" <<'PY'
from pathlib import Path
import re
import sys

source, target, old, new = sys.argv[1:]
text, count = re.subn(rf"(?m)^(\s+image:\s*)(['\"]?){re.escape(old)}\2[ \t]*$", lambda m: m[1] + new,
                      Path(source).read_text())
if count != 1:
    raise SystemExit(f"Expected one 'image: {old}' line in {source}, found {count}.")
Path(target).write_text(text)
PY
}

compare_models() (
  temp=$(mktemp -d)
  trap 'rm -rf -- "$temp"' EXIT
  "${before[@]}" config --format json > "$temp/before.json"
  "${after[@]}" config --format json > "$temp/after.json"
  python3 - "$temp" "$service" "$previous_image" "$next_image" <<'PY'
import json
from pathlib import Path
import sys

temp, service, old_image, new_image = sys.argv[1:]
before, after = (json.loads((Path(temp) / name).read_text()) for name in ("before.json", "after.json"))
images = [model["services"][service].pop("image") for model in (before, after)]
if images != [old_image, new_image] or before != after:
    raise SystemExit("The rollout would change more than the sidecar image.")
print("Compose changes only the sidecar image.")
PY
)

probe_image() {
  docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
    --user 10001:10001 --entrypoint python "$next_image" -c '
import subprocess
import sys

import automation
import directory_reports
import subtitle_maintenance

subprocess.run([sys.executable, "-m", "pip", "--no-cache-dir", "check"], check=True)
subprocess.run(["dpkg-query", "-W", "ffmpeg", "iso-codes"], check=True)
print("Candidate modules loaded as an unprivileged user.")
'
}

check() {
  [[ "$(inspect '{{.State.Running}}')" == true ]] || fail "The $container container is not running."
  [[ "$(label org.opencontainers.image.revision)" != "$revision" ]] || fail "Revision $revision is already running."
  if [[ ! -f IMAGE_ID ]] || [[ "$(image_id "$next_image" 2>/dev/null)" != "$(<IMAGE_ID)" ]]; then
    bash build-image.sh "$next_image"
  fi
  save_previous
  load_previous
  printf 'running=%s health=%s\n' "$previous_revision" "$(inspect '{{.State.Health.Status}}')"
  [[ "$(image_id "$previous_image")" == "$previous_id" ]] || fail "Tag $previous_image no longer names the running image."
  swap_image "$previous_overlay" "$overlay" "$previous_image" "$next_image"
  explain_installed
  compare_models
  docker exec "$container" python -c '
from automation import CLEAN_MODE, EMPTY_DIRECTORY_CLEANUP, MEDIA_SENTINEL, ROOTS, SUBTITLES_ENABLED
needs_sentinel = SUBTITLES_ENABLED or EMPTY_DIRECTORY_CLEANUP or CLEAN_MODE == "apply"
if not all(root.is_dir() for root in ROOTS) or (needs_sentinel and not MEDIA_SENTINEL.is_file()):
    raise SystemExit("The media roots or sentinel are unavailable.")
'
  probe_image
  printf 'Ready to replace %s with %s.\n' "$previous_revision" "$revision"
}

subtitles_enabled() { [[ "$(docker exec "$container" printenv AUTOMATION_SUBTITLES)" == 1 ]]; }

pause_subtitles() {
  local state
  subtitles_enabled || return 0
  state=$(maintenance status)
  if [[ "$state" != pause=none\ * && ! -f PAUSED ]]; then
    printf '%s\n' "$state"
    fail 'Subtitle work is already paused. Resume it before the rollout.'
  fi
  touch PAUSED
  maintenance pause all
}

resume_subtitles() {
  [[ -f PAUSED ]] || return 0
  if maintenance resume; then
    rm -f -- PAUSED
  else
    printf 'Subtitle work is still paused. Check it after recovery.\n' >&2
    return 1
  fi
}

busy_reason() {
  if [[ -f PAUSED && "$(maintenance status)" != *"state=paused active=0 active_backfill=0 staged=0"* ]]; then
    printf 'subtitle work'
    return
  fi
  docker exec "$container" python -c '
from contextlib import closing
import sqlite3
with closing(sqlite3.connect("file:/config/state.db?mode=ro", uri=True, timeout=5)) as db:
    row = db.execute("SELECT kind FROM tasks WHERE status=? LIMIT 1", ("running",)).fetchone()
print(f"a Stash {row[0]} task" if row else "", end="")
'
}

wait_until_idle() {
  local reason last='' deadline=$((SECONDS + wait_seconds))
  while true; do
    reason=$(busy_reason) || fail 'Could not read the sidecar queue. Nothing was changed.'
    [[ -n "$reason" ]] || return 0
    if [[ "$reason" != "$last" ]]; then
      printf 'Waiting up to %s seconds for %s to finish.\n' "$((deadline - SECONDS))" "$reason"
      last=$reason
    fi
    (( SECONDS < deadline )) || fail 'The sidecar is still busy. Nothing was changed. Try again later.'
    sleep 5
  done
}

save_checkpoint() {
  local directory
  directory=$(mktemp -d "$kit/checkpoint.XXXXXX")
  docker exec "$container" python -c '
from contextlib import closing
import sqlite3
import sys
with closing(sqlite3.connect("file:/config/state.db?mode=ro", uri=True, timeout=5)) as db, \
        closing(sqlite3.connect(":memory:")) as copy:
    db.backup(copy)
    sys.stdout.buffer.write(copy.serialize())
' > "$directory/state.db"
  python3 - "$directory/state.db" <<'PY'
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

with closing(sqlite3.connect(Path(sys.argv[1]).as_uri() + "?mode=ro", uri=True)) as db:
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise SystemExit("The SQLite checkpoint is damaged.")
PY
  printf 'Verified private SQLite checkpoint in %s\n' "$directory"
}

wait_until_healthy() {
  local health deadline=$((SECONDS + 300))
  while health=$(inspect '{{.State.Health.Status}}'); [[ "$health" != healthy ]]; do
    if [[ "$health" == unhealthy || "$(inspect '{{.State.Running}}')" != true ]] || (( SECONDS >= deadline )); then
      return 1
    fi
    sleep 2
  done
}

# Arguments: expected revision, then the Compose command to run.
replace_container() {
  local expected=$1
  shift
  "$@" up -d --no-deps --no-build --pull never "$service"
  [[ "$(label org.opencontainers.image.revision)" == "$expected" ]] || fail 'An unexpected revision is running.'
  resume_subtitles
  wait_until_healthy || fail "The sidecar did not become healthy. Inspect it with: docker logs --tail 50 $container"
  show_status
}

show_status() {
  printf 'revision=%s health=%s restarts=%s started=%s\n' "$(label org.opencontainers.image.revision)" \
    "$(inspect '{{.State.Health.Status}}')" "$(inspect '{{.RestartCount}}')" "$(inspect '{{.State.StartedAt}}')"
  if subtitles_enabled; then maintenance status; fi
}

apply() {
  check
  trap 'undo_install || true; resume_subtitles || true' EXIT
  pause_subtitles
  wait_until_idle
  save_checkpoint
  install_overlay
  replace_container "$revision" "${deploy[@]}"
  printf 'Rollout complete. To undo it, run: bash %s/rollout.sh rollback\n' "$kit"
}

rollback() {
  local current files file
  load_previous
  [[ "$(image_id "$previous_image")" == "$previous_id" ]] || fail "Tag $previous_image no longer names the previous image."
  [[ "$(label org.opencontainers.image.revision)" == "$revision" ]] || fail "Revision $revision is not deployed."
  # The running container names the files to change back, which may differ from the earlier ones.
  IFS=, read -r -a files <<< "$(label com.docker.compose.project.config_files)"
  current=${files[-1]}
  if [[ ! "$current" -ef "$overlay" ]]; then
    [[ -w "$current" ]] || fail "You cannot write to $current."
    swap_image "$current" "$kit/compose.rollback.yml" "$next_image" "$previous_image"
    before=("${compose[@]}")
    for file in "${files[@]}"; do before+=(-f "$file"); done
  fi
  trap 'resume_subtitles || true' EXIT
  if [[ "$(inspect '{{.State.Running}} {{.State.Health.Status}}')" == 'true healthy' ]]; then
    pause_subtitles
    wait_until_idle
  else
    printf 'The sidecar is not healthy, so rollback will not wait for active work.\n'
  fi
  [[ "$current" -ef "$overlay" ]] || cat -- "$kit/compose.rollback.yml" > "$current"
  replace_container "$previous_revision" "${before[@]}"
}

open_log() {
  mkdir -p -- "$log_dir"
  # A shared parent such as /var/tmp could hold a directory planted by another user.
  [[ -d "$log_dir" && ! -L "$log_dir" && -O "$log_dir" ]] || fail "$log_dir must be a directory you own."
  log=$log_dir/$(date -u +%Y%m%dT%H%M%SZ)-${revision:0:7}-$1.log
  (set -o noclobber; : > "$log")
  if [[ -n "$log_group" ]]; then
    chgrp -- "$log_group" "$log_dir" "$log"
    chmod 0750 "$log_dir"
    chmod 0640 "$log"
  fi
}

action=${1:-}
case "$action" in
  check | apply | rollback | status) ;;
  subtitles) shift; maintenance "$@"; exit ;;
  directories) shift; docker exec "$container" python -m directory_reports "$@"; exit ;;
  *) usage ;;
esac
(( $# == 1 )) || usage
sha256sum --check --quiet SHA256SUMS
revision=$(<REVISION)
next_image=stash-automation-sidecar:git-${revision:0:7}
open_log "$action"
set +e
(
  set -e
  case "$action" in
    check) check ;;
    apply) apply ;;
    rollback) rollback ;;
    status) show_status ;;
  esac
) 2>&1 | tee -ai "$log"
result=${PIPESTATUS[0]}
printf 'action=%s exit=%s\n' "$action" "$result" | tee -ai "$log"
printf 'Log saved to %s\n' "$log"
exit "$result"
