# Stash automation v4.1

Docker sidecar for Stash v0.32.0 that watches media directories recursively
for file changes using Linux inotify. The watcher queues scans for changed
paths. Periodic root scans catch changes missed while the watcher was offline.

The watcher has been tested with media stored on an ext4 filesystem. If you
use another filesystem or mount type, verify that file changes made by your
downloaders or other tools produce inotify events inside the container.

Scheduled maintenance is optional and disabled by default. You can apply
watcher-driven changes with `AUTOMATION_APPLY=1` while keeping scheduled
maintenance off. Set `AUTOMATION_MAINTENANCE=1` and supply a schedule to
enable maintenance.

Upgrades from v4 keep the existing `/config/state.db` and Stash API
secret in `/run/secrets/stash_api_key`. The sidecar does not require host
networking, privileged mode, or the Docker socket.

## Runtime configuration

| Setting | Default | Purpose |
| --- | --- | --- |
| `STASH_URL` | `http://stash:9999/graphql` | Stash GraphQL address reachable from the sidecar. |
| `AUTOMATION_MEDIA_ROOTS` | `/media/library` | Colon-separated absolute media directories inside the sidecar. Use paths Stash can also resolve. |
| `AUTOMATION_MEDIA_SENTINEL` | `.stash-automation-volume-ok` inside the first media root | Absolute path to a marker on the mounted media volume. |
| `AUTOMATION_TZ` | `UTC` | IANA timezone for scheduled maintenance. |
| `AUTOMATION_MAINTENANCE_SCHEDULE` | `[]` | JSON array of maintenance entries. |

## Modes

* `AUTOMATION_APPLY=0` (default): no Stash mutations.
* `AUTOMATION_APPLY=1`: apply Scan, Generate pHash, and Identify jobs. Scheduled
  maintenance also requires `AUTOMATION_MAINTENANCE=1`.
* `AUTOMATION_MAINTENANCE=1`: enable the configured maintenance jobs
  when `AUTOMATION_APPLY=1`.
* `AUTOMATION_CLEAN_MODE=off` (default): hold cleanup jobs.
* `AUTOMATION_CLEAN_MODE=dry-run`: invoke Stash Clean with `dryRun:true`.
* `AUTOMATION_CLEAN_MODE=apply`: actual Stash Clean for missing-file database
  references in the affected monitored directories. Requires the media sentinel.
* `AUTOMATION_GENERATED_CLEAN_MODE=off` (default): do not run generated-file cleanup.
* `AUTOMATION_GENERATED_CLEAN_MODE=dry-run`: weekly generated-content cleanup simulation.
* `AUTOMATION_GENERATED_CLEAN_MODE=apply`: allow actual weekly generated-content cleanup;
  also protected by media-root/sentinel checks. This is separate from normal library cleanup.
* `AUTOMATION_WEEKLY_GENERATE=0` (default): avoid resource-heavy weekly bulk
  generation; individual new scenes still get pHashes and scan artifacts.
* `AUTOMATION_WEEKLY_GENERATE=1`: allow scheduled bulk missing-artifact generation.
* `AUTOMATION_RESCAN_SECONDS=21600`: root reconciliation every 6 hours.

## Automatic subtitles

`AUTOMATION_SUBTITLES=1` enables discovery from Stash when the monitored roots
and media sentinel are available. Discovery records per-video candidates in
the sidecar state database. The subtitle queue orders eligible videos by their
Stash file import date, newest first. `AUTOMATION_SUBTITLE_BACKFILL=1` also makes
videos imported before the first subtitle discovery eligible. Both settings
default to `0`.

With `AUTOMATION_APPLY=1`, the worker waits for the video to stabilize and
skips it if it finds an embedded or matching external caption. It sends a
short audio sample to Subgen for language detection and uploads audio for
English transcription or direct translation. It publishes `<video stem>.en.srt`
beside the video and queues a selective Stash scan without artifact generation.
The original video is opened read-only. Caption publication requires write
access to the video directory and a filesystem that supports hard links.

| Setting | Default | Purpose |
| --- | --- | --- |
| `AUTOMATION_SUBGEN_URL` | `http://subgen:9000` | Internal Subgen base URL. |
| `AUTOMATION_SUBTITLE_LLAMA_PROPS_URL` | Empty | Private llama.cpp `GET /props` URL. An unknown state uses the sleeping-model memory threshold. |
| `AUTOMATION_SUBTITLE_MEMINFO` | `/proc/meminfo` | File exposing host `MemAvailable`. |
| `AUTOMATION_SUBTITLE_MEM_PRESSURE` | `/proc/pressure/memory` | File exposing host memory PSI. |
| `AUTOMATION_SUBTITLE_RAM_SLEEPING_GIB` | `15` | Available RAM required when llama.cpp is sleeping or its state is unknown. |
| `AUTOMATION_SUBTITLE_RAM_LOADED_GIB` | `8` | Available RAM required when llama.cpp is confirmed loaded. |
| `AUTOMATION_SUBTITLE_MAX_MEMORY_PSI` | `2` | Defer when memory PSI `full avg60` exceeds this percentage. |
| `AUTOMATION_SUBTITLE_BACKFILL_INTERVAL_SECONDS` | `900` | Minimum time after sending backfill audio to Subgen before starting another backfill job. |
| `AUTOMATION_SUBTITLE_ASR_TIMEOUT_SECONDS` | `18060` | Read timeout for the Subgen inference request. |
| `AUTOMATION_SUBTITLE_MAX_DURATION_SECONDS` | `14400` | Maximum video duration for automatic subtitles. |
| `AUTOMATION_SUBTITLE_CLEANUP` | `off` | Choose `off`, `srt`, or `srt-and-directory`. |

Keep cleanup `off` while verifying subtitle generation and playback. Set `srt`
to allow removal of a tracked, unedited generated SRT after its video has been
missing through the cleanup grace period. Set `srt-and-directory` to also
remove the immediate empty directory below a watched root. Both modes require a
healthy media mount. If other entries remain, `srt-and-directory` removes the
tracked SRT and logs why it kept the directory. Existing explicit settings of
`0` and `1` map to `off` and `srt-and-directory`.

Before enabling apply mode for subtitles on a new installation, verify the
sidecar's host metrics against the host and confirm that Stash discovers and
plays a generated caption after a selective scan. The sidecar needs private
network access to Subgen and optionally to the llama.cpp status route.

## Safety

Actual metadata cleaning is restricted to affected directories under the
watched roots, and to those roots for scheduled cleanup. Metadata cleanup
only changes Stash records. A media-volume sentinel must exist
for any real metadata cleanup or generated-content cleanup; it must live on
the mounted media disk, not in the app configuration directory. If the media
folders are not accessible, cleaning is held. A scheduled backup does **not**
include filesystem-backed blobs. Back up the configured Stash blob directory
separately.

## Container health

The image includes a Docker health check. After startup, the sidecar records
local progress while its watcher and any enabled subtitle worker are alive.
The check becomes unhealthy if the heartbeat is missing or stops advancing
for 10 minutes. It requires a writable `/tmp` and uses local state, so Stash
or Subgen availability and transcription duration are independent of the
health check.

## Maintenance schedule

Each JSON entry specifies a unique `name`, a `job`, and a start time `at` in
`HH:MM` format. Omit `weekdays` to run daily, or specify an array of integers
from Monday (`0`) through Sunday (`6`). These example entries run a daily
backup and a Sunday scan.

```json
[
  {"name": "daily-backup", "job": "backup", "at": "02:00"},
  {"name": "weekly-scan", "job": "scan_roots", "at": "04:00", "weekdays": [6]}
]
```

Available jobs are `backup`, `scan_roots`, `generate_all`, `clean_roots`,
`clean_generated`, `optimize`, and `autotag`. Generation and cleanup jobs also
require their corresponding mode settings.

The dispatcher sends one task at a time and waits for Stash's current jobs.
Scheduled tasks are recorded once per named task per date and queued only
within a 45-minute window, including short downtime.

## Development checks

Run the isolated tests with `python -m unittest discover -s tests -v` after
installing the project requirements and FFmpeg. The GitHub Actions container
check builds the sidecar image and runs the same suite inside it with networking
disabled. Production releases are reviewed and deployed manually.

## Important

Stash's `backupDatabase` is a synchronous API call, not a job ID. Configure
Stash > Settings > System > Backup directory to a persistent backup location
before scheduling backups.

For unknown/stale Stash jobs, the automation records `unknown` and does not
blindly retry. Inspect the task and Stash logs before manually requeueing.
`attempted` means Identify finished; it doesn't guarantee a StashDB match.
