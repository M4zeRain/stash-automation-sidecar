#!/usr/bin/env bash
# Rehearse check, apply, and rollback against a disposable sidecar and a stub Stash server.
set -euo pipefail

repo=$(git -C "$(dirname -- "${BASH_SOURCE[0]}")" rev-parse --show-toplevel)
work=$(mktemp -d)
project=stash-automation-rehearsal
export XDG_CONFIG_HOME=$work/config ROLLOUT_CONTAINER=$project ROLLOUT_LOG_DIR=$work/logs
ROLLOUT_LOG_GROUP=$(id -gn)
export ROLLOUT_LOG_GROUP
trap 'docker compose --project-name "$project" down --volumes --timeout 2 >/dev/null 2>&1 || true; rm -rf -- "$work"' EXIT

expect() {
  local actual
  actual=$(docker container inspect --format \
    '{{index .Config.Labels "org.opencontainers.image.revision"}} {{.State.Health.Status}}' "$project")
  if [[ "$actual" != "$1 healthy" ]]; then
    printf 'Expected %s healthy, found %s\n' "$1" "$actual" >&2
    exit 1
  fi
  [[ "$(docker exec "$project" python -m subtitle_maintenance status)" == pause=none\ * ]]
}

rollout() { bash "$work/new/rollout.sh" "$@"; }

refused() {
  if rollout "$@"; then
    printf 'rollout.sh %s should have failed.\n' "$*" >&2
    exit 1
  fi
}

git clone -q --no-local "$repo" "$work/repo"
git -C "$work/repo" -c user.name=rehearsal -c user.email=rehearsal@example.invalid commit -q --allow-empty -m 'Rehearsal'
bash "$work/repo/scripts/package-release-source.sh" HEAD^ "$work/old"
bash "$work/repo/scripts/package-release-source.sh" HEAD "$work/new"
old=$(<"$work/old/REVISION")
new=$(<"$work/new/REVISION")
for file in stash-automation.yml stash_automation.py stash-automation.js stash-automation.css; do
  grep -q "  plugin/stash-automation/$file\$" "$work/new/SHA256SUMS"
done
bash "$work/old/build-image.sh"

# Stands in for a Docker failure while the container is being replaced.
real_docker=$(command -v docker)
mkdir "$work/bin"
cat > "$work/bin/docker" <<SH
#!/usr/bin/env bash
if [[ -f "$work/fail-up" && " \$* " == *" up "* ]]; then
  echo 'Simulated Docker failure.' >&2
  exit 1
fi
exec "$real_docker" "\$@"
SH
chmod +x "$work/bin/docker"
export PATH=$work/bin:$PATH

override=$work/stack/docker-compose.override.yml
names_image() { grep -q "image: stash-automation-sidecar:git-${1:0:7}\$" "$override"; }

mkdir -p "$work/stack/media" "$work/earlier-kit"
touch "$work/stack/media/.stash-automation-volume-ok"
printf 'rehearsal' > "$work/stack/api-key"
cat > "$work/stack/stash.py" <<'PY'
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path


class Stash(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers['Content-Length']))
        busy = Path('/media/library/busy').exists()
        body = json.dumps({'data': {
            'findScenes': {'count': 0, 'scenes': []}, 'jobQueue': [], 'metadataScan': '1',
            'configuration': {'defaults': {'scan': {}}},
            'findJob': {'status': 'RUNNING' if busy else 'FINISHED', 'error': None},
        }}).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


HTTPServer(('', 9999), Stash).serve_forever()
PY
cat > "$work/stack/docker-compose.yml" <<YAML
services:
  stash:
    image: stash-automation-sidecar:git-${old:0:7}
    command: ["python", "/stash.py"]
    healthcheck:
      test: ["CMD", "python", "-c", "import socket; socket.create_connection(('localhost', 9999))"]
      interval: 1s
    volumes: ["./stash.py:/stash.py:ro", "./media:/media/library"]
  sidecar:
    image: stash-automation-sidecar:outdated
    container_name: $project
    init: true
    depends_on: {stash: {condition: service_healthy}}
    environment: {AUTOMATION_APPLY: "1"}
    healthcheck:
      test: ["CMD", "python", "/app/healthcheck.py"]
      interval: 2s
      start_period: 60s
    secrets: [stash_api_key]
    volumes: ["state:/config", "./media:/media/library"]
volumes:
  state: {}
secrets:
  stash_api_key: {file: ./api-key}
YAML
cat > "$work/earlier-kit/compose.stash-automation.yml" <<YAML
services:
  sidecar:
    image: stash-automation-sidecar:git-${old:0:7}
    environment: {AUTOMATION_SUBTITLES: "1", AUTOMATION_API_PORT: "9998"}
YAML
docker compose --project-name "$project" --project-directory "$work/stack" \
  -f "$work/stack/docker-compose.yml" -f "$work/earlier-kit/compose.stash-automation.yml" up -d --wait
expect "$old"

echo '== check changes nothing'
rollout check
expect "$old"
[[ ! -e "$override" ]]

echo '== check leaves an unrelated override file alone'
touch "$work/stack/compose.override.yml"
output=$(rollout check)
[[ "$output" == *'compose.override.yml already exists'* ]]
rm "$work/stack/compose.override.yml"

echo '== apply gives up while a Stash task is running'
touch "$work/stack/media/busy"
docker exec "$project" python -c '
import sqlite3
with sqlite3.connect("/config/state.db", timeout=30) as db:
    db.execute("DELETE FROM tasks")
    db.execute("INSERT INTO tasks(kind,target,job_id,status,updated_at) VALUES(?,?,?,?,0)",
               ("scan", "/media/library", "1", "running"))
'
ROLLOUT_WAIT_SECONDS=5 refused apply
expect "$old"
docker exec "$project" python -c '
import sqlite3
with sqlite3.connect("/config/state.db", timeout=30) as db:
    db.execute("DELETE FROM tasks")
'
rm "$work/stack/media/busy"
[[ ! -e "$override" ]]

echo '== a failed replacement leaves no Compose file behind'
touch "$work/fail-up"
refused apply
rm "$work/fail-up"
expect "$old"
[[ ! -e "$override" ]]

echo '== apply, then refuse to apply twice'
rollout apply
expect "$new"
refused apply
names_image "$new"

echo '== starting the stack the usual way keeps the new image'
(cd "$work/stack" && docker compose --project-name "$project" up -d --wait)
expect "$new"

echo '== another container can read the API with the key'
docker compose --project-name "$project" exec -T stash python - <<'PY'
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen

address = 'http://sidecar:9998/v1/status'
status = json.load(urlopen(Request(address, headers={'ApiKey': 'rehearsal'}), timeout=10))
if status['health'] or not status['subtitles']['initialized']:
    raise SystemExit(f'Unexpected status: {status}')
try:
    urlopen(address, timeout=10)
except HTTPError as error:
    if error.code != 401:
        raise
else:
    raise SystemExit('The API answered without a key.')
PY
[[ -z "$(docker container port "$project")" ]]

echo '== rollback'
rollout rollback
expect "$old"
names_image "$old"

echo '== a failed replacement restores the installed Compose file'
touch "$work/fail-up"
refused apply
rm "$work/fail-up"
expect "$old"
names_image "$old"

echo '== rollback after the new container stops'
rollout apply
names_image "$new"
docker stop --timeout 2 "$project" >/dev/null
rollout rollback
expect "$old"
names_image "$old"
rollout status

echo '== logs are complete and group readable'
[[ "$(stat -c %a "$work/logs")" == 750 ]]
for log in "$work"/logs/*.log; do
  [[ "$(stat -c %a "$log")" == 640 ]]
  [[ "$(tail -n 1 "$log")" =~ ^action=[a-z]+\ exit=[01]$ ]]
done
echo 'Rollout rehearsal passed.'
