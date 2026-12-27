# Operations

## First start

If the sidecar cannot use Stash, it says why in its log and tries again every 15 seconds.
Read the log with `docker compose logs --tail 20 stash-automation`.

| Message | What to do |
| --- | --- |
| `Cannot read the Stash API key` | Check that `secrets/stash_api_key` exists next to `compose.yml`. |
| `Stash rejected the API key` | Copy the key again from **Settings > Security** in Stash. |
| `Cannot reach Stash` | Check `STASH_URL` and `STASH_NETWORK` in `.env`. Use Stash's container name, not `localhost`, and the port Stash uses inside its container, not a different one published on the host. |
| `is not the Stash GraphQL API` | End `STASH_URL` with `/graphql`. |
| `is not in the Stash library` | Set `MEDIA_CONTAINER_PATH` to the path that Stash uses inside its container. The message lists the paths in Stash's library. |
| `Stash has no default Identify sources` | In Stash, turn on **Advanced mode** in **Settings**, open **Tasks > Identify…**, choose your sources, and select **Set as default**. |

Run `docker compose up -d` after you change `.env`.

## Manage it without the plugin

The [Stash plugin](plugin.md) is optional. Each of its buttons has a command. Run them
from the folder with the sidecar's Compose file, and put this in front:

```sh
docker compose exec -T stash-automation python -m
```

| Plugin | Command |
| --- | --- |
| Queue status | `subtitle_maintenance queue` |
| Waiting, failed, skipped, or finished videos | `subtitle_maintenance jobs --status failed` |
| **Pause** and **Resume** | `subtitle_maintenance pause all` and `subtitle_maintenance resume` |
| **Retry** and **Retry all** | `subtitle_maintenance requeue --file-id 123 --apply` or `--status failed --apply` |
| **Remove** | `subtitle_maintenance remove-caption --file-id 123 --apply` |
| **Restore** and **Use previous** | `subtitle_maintenance restore-caption --file-id 123 --apply` |
| **Regenerate** | `subtitle_maintenance regenerate --file-id 123 --apply` |
| **Folders** | `directory_reports --leftovers` |
| **Keep** and **Show again** | `directory_reports --keep FOLDER` and `--show-again FOLDER` |
| **Delete** and **Delete now** | `directory_reports --delete FOLDER`, then the same with `--confirm`, and `--now` to skip the wait |

The commands with `--apply` need all subtitle work
[paused](#pause-subtitle-work) first. Without `--apply` they only show what would happen.

A file ID is Stash's number for the video file, not for the scene. To find it, run
`subtitle_maintenance jobs --status finished --scene-ids`, which lists each file ID with
its path and scene.

## Maintenance schedule

Set `AUTOMATION_MAINTENANCE=1` to enable scheduled work in apply mode. Set
`AUTOMATION_TZ` to an IANA timezone for the schedule. The default is `UTC`.
`AUTOMATION_MAINTENANCE_SCHEDULE` defaults to an empty JSON array. Each entry
specifies a unique `name`, a `job`, and a start time `at` in `HH:MM` format.
Omit `weekdays` to run daily, or specify integers from Monday (`0`) through
Sunday (`6`).

```json
[
  {"name": "daily-backup", "job": "backup", "at": "02:00"},
  {"name": "weekly-scan", "job": "scan_roots", "at": "04:00", "weekdays": [6]}
]
```

Available jobs are `backup`, `scan_roots`, `generate_all`, `clean_roots`,
`clean_generated`, `optimize`, and `autotag`. Bulk generation requires
`AUTOMATION_WEEKLY_GENERATE=1`, which defaults to `0`. The cleanup jobs depend
on their respective [cleanup modes](configuration.md).

The dispatcher sends one task at a time and waits for Stash's current jobs.
It queues a scheduled task once per name per date within a 45-minute window.
Configure a Stash database backup directory before scheduling backups. A
scheduled backup covers the database. Back up filesystem-backed Stash blobs
separately.

## Build a reviewed revision

Package a reviewed commit from a Linux development checkout with Git,
Bash, GNU tar, and gzip available. Choose an output directory that does
not already exist. Build locally or copy the directory to a Docker host.

```sh
bash scripts/package-release-source.sh main ./release-source
bash ./release-source/build-image.sh
```

The bundle contains the Git source archive, full revision, build scripts,
[Stash plugin](plugin.md), and SHA-256 manifest. The build verifies those checksums, checks the
revision embedded in the archive and in the built image label, and
writes the image ID to `IMAGE_ID`. Pass an image tag to `build-image.sh`
if you need a tag other than the default derived from the commit. The
GitHub container check builds through the same scripts.

## Publish a version

Set the same version in `automation.py` and in the plugin's manifest, and merge it.
Once that revision has been verified, push a tag such as `v4.12.0`. The **Publish release** workflow
then builds and tests the image for x86_64 and ARM64, pushes it to the GitHub container
registry, and creates a release with the plugin and its `index.yml`. If a run fails, start
it again from the Actions page with the same tag.

## Roll out a reviewed revision

The bundle includes `rollout.sh`, which replaces the image of a sidecar that
already runs under Docker Compose. It reads the running container to find the
current image and Compose files. The last Compose file must set the sidecar's
`image`. The Docker host also needs Python 3.

1. Run `bash rollout.sh check`. It builds the image, confirms that only the
   sidecar image would change, and loads the new image in an isolated container.
2. Run `bash rollout.sh apply`. It pauses subtitle work, waits up to 15 minutes
   for active work to finish, saves a private SQLite checkpoint, and replaces
   the container. It finishes when the sidecar is healthy.
3. To return to the earlier image, run `bash rollout.sh rollback`.

The rollout sets the image in the last Compose file when that file is in the
project directory. If the file is in an earlier bundle instead, the rollout
moves its settings to an override file beside the main one, such as
`docker-compose.override.yml`. Compose loads that file automatically, so a plain
`docker compose up -d` in the project directory keeps the deployed sidecar.

If an override file already exists or you can't write to the project directory,
`check` says so and the image stays in the bundle's
`compose.stash-automation.yml`. Then keep the bundle directory while its
revision is deployed, and include that file in every Compose command.

Keep the bundle directory for as long as you might want to roll back. Run `bash rollout.sh status` to check the sidecar later. Use
`bash rollout.sh subtitles` and `bash rollout.sh directories` to run the
maintenance commands described below.

Each `check`, `apply`, `rollback`, and `status` run saves its output under
`/var/tmp/stash-automation-rollouts`. Only your account can read the logs by
default. To share them with a group, or to change other defaults, create
`~/.config/stash-automation-rollout.conf`.

```sh
ROLLOUT_LOG_GROUP=users
```

| Setting | Default | Purpose |
| --- | --- | --- |
| `ROLLOUT_CONTAINER` | `stash-automation` | Name of the running sidecar container. |
| `ROLLOUT_WAIT_SECONDS` | `900` | Longest wait for active work to finish. |
| `ROLLOUT_LOG_DIR` | `/var/tmp/stash-automation-rollouts` | Directory for rollout logs. |
| `ROLLOUT_LOG_GROUP` | Empty | Group that can read the logs. |

## Container health

`docker compose ps` shows the image's Docker health check. After startup, the
sidecar records local progress while its watcher and any enabled subtitle
worker are alive. The check uses a heartbeat in writable `/tmp` and allows 10
minutes without progress. It runs independently of Stash and Subgen
availability.

## Pause subtitle work

Run these commands from the sidecar's Compose project.

```sh
docker compose exec -T stash-automation python -m subtitle_maintenance pause backfill
docker compose exec -T stash-automation python -m subtitle_maintenance status
docker compose exec -T stash-automation python -m subtitle_maintenance resume
```

`pause backfill` stops new backfill claims while new imports can still run.
Use `pause all` for maintenance that needs the entire subtitle queue to drain.
The active job can finish. `status` reports `draining` until the requested scope
has no active claim, then `paused`. Staged captions and any Subgen inference
hold appear separately. The pause persists across container restarts and
`resume` restores the configured queue behavior.

The worker holds an exclusive lock beside the queue database while running.
On restart it attempts to recover staged captions before requeuing interrupted
claims from a previous lock owner without charging an attempt. A Subgen request
that may still be running keeps inference held through the previous lease.
Claims created by older releases keep their original lease. For an orderly
shutdown, pause all subtitle work and wait for `state=paused` and `staged=0`.

## Inspect subtitle job counts

```sh
docker compose exec -T stash-automation python -m subtitle_maintenance queue
```

The summary counts listed jobs by status for new imports and backfill.
`queue_backfill=1` means discovery has enabled backfill in SQLite. Pending
and running counts show whether any backfill work remains. The command
reads a SQLite snapshot without contacting Stash or Subgen.

Add `--timing` to see the configured backfill interval, the last backfill
inference submission, and any active cooldown deadline in UTC.

```sh
docker compose exec -T stash-automation python -m subtitle_maintenance queue --timing
```

The cooldown applies to backfill. Ready new imports can still run when they
meet the worker's other claim conditions.

To inspect the jobs behind those counts, use the read-only job listing.

```sh
docker compose exec -T stash-automation python -m subtitle_maintenance jobs --status skipped
docker compose exec -T stash-automation python -m subtitle_maintenance jobs --status failed --backfill-only
```

The command prints one JSON record per listed job, with its Stash file ID,
origin, attempt count, recorded skip reason and last error. It includes skips
that the requeue command protects, such as a file with no audio. Older jobs
can have a null skip reason. The stored error text can provide more detail.

Add `--scene-ids` to look up matching Stash scenes for each listed job.

```sh
docker compose exec -T stash-automation python -m subtitle_maintenance jobs --status failed --scene-ids
```

This opt-in lookup reads Stash GraphQL. A `scene_ids` entry such as `["123"]`
identifies `/scenes/123` in the Stash UI. An empty array means no scene matched
the stored file ID and path at lookup time. The job and its reason still
appear when its file is gone.

Use `--language` to match a stored source-audio language code across all job
statuses, or combine it with `--status` to narrow the results.

```sh
docker compose exec -T stash-automation python -m subtitle_maintenance jobs --language fr --status finished --scene-ids
```

`detected_language` is the recorded source-audio label. It can be null when
the worker did not run language detection, such as when it extracted an
embedded caption.

Use `jobs --status pending` to see the last recorded deferral or failure
and the earliest retry time in UTC. A null `retry_at` means the job has no
per-job delay. Resource checks, a pause, or the backfill interval can still
delay the next claim.

## Selective subtitle requeue

`requeue` previews listed jobs by default. Select them by `--status`, exact
`--reason`, or repeated `--file-id` values. Combine selectors to narrow the
result. Add `--backfill-only` to restrict the selection to backfill.

```sh
docker compose exec -T stash-automation python -m subtitle_maintenance requeue \
  --status failed --reason 'Subgen returned an invalid subtitle interval' --backfill-only
```

Check the file IDs in the preview. To apply, use `pause all`, wait for the queue
to drain and for staged output to clear, then repeat the command with
`--apply`. The command saves a private SQLite backup beside the database before
resetting the selected jobs. Use `--backup` with an unused path inside the
container to choose a different backup location. Requeue preserves the jobs'
media metadata and detected language. Use `resume` when you are ready to
continue processing.

Skipped jobs require an explicit reason or file ID to requeue. Known no-audio
and no-usable-cue skips are protected. To find historical embedded-caption
skips, run the read-only audit. It reports file IDs and extractable languages
using FFprobe and the configured caption preferences.

```sh
docker compose exec -T stash-automation python -m subtitle_maintenance audit-embedded
```

## Recheck spoken languages

`check-language` samples finished videos again and reports what Subgen hears.
It does not change jobs or captions. Pause all subtitle work and wait for the
active job to finish first.

```sh
docker compose exec -T stash-automation python -m subtitle_maintenance pause all
docker compose exec -T stash-automation python -m subtitle_maintenance check-language --language nn --limit 5
docker compose exec -T stash-automation python -m subtitle_maintenance resume
```

Each line shows a file ID, the recorded language, and the language heard in
each sample. `result` is the language the subtitle worker would choose from
those samples. When no two samples agree on a language, `agreed` is `false`.
This is often a sign of noise, music, or little speech. The last line counts the
results. Select videos with `--language` or `--file-id`.

## Measure speech

A language result does not prove that a video contains speech. Whisper can report
English for noise, and `check-language` can then show `agreed` as `true`.

`check-speech` measures speech in finished videos with
[Silero VAD](https://github.com/snakers4/silero-vad). It runs on the CPU inside
the sidecar, does not contact Subgen, and does not change jobs or captions. You
do not need to pause subtitle work. The detector is installed only on x86_64.

```sh
docker compose exec -T stash-automation python -m subtitle_maintenance check-speech --file-id 123 --file-id 456
docker compose exec -T stash-automation python -m subtitle_maintenance check-speech --all
```

Select videos with `--file-id`, `--language` or `--all`, and use `--limit` to
check fewer. Each line reports:

| Field | Meaning |
| --- | --- |
| `duration_seconds` | Length of the audio track that the subtitle worker would use. |
| `speech_seconds` | Total time that the detector scored as speech. |
| `confident_seconds` | The part of that time with a high score. |
| `longest_seconds` | The longest unbroken stretch of speech, to a tenth of a second. |
| `little_speech` | Whether that stretch is under `AUTOMATION_SUBTITLE_MIN_SPEECH_SECONDS`. New videos like this are skipped. |

The last line adds the audio checked, elapsed time, CPU time and peak memory. In
a development test, one hour of 720p video took about 13 seconds and 135 MiB.
The detector can miss whispering and can count other voice sounds as speech, so
compare its results with videos you know.

## Regenerate selected subtitles

`regenerate` replaces captions that the sidecar generated, for example after
`check-language` hears a different language than the one recorded. Confirm first
that the video contains speech. Select each
video by its Stash file ID. Without `--apply`, the command only previews.

```sh
docker compose exec -T stash-automation python -m subtitle_maintenance regenerate --file-id 123 --file-id 456
```

Each line shows `eligible` or the reason the file is refused.

| Reason | Meaning |
| --- | --- |
| `not_listed` | Stash no longer lists the file, or the ID is wrong. |
| `not_finished` | The subtitle job has not finished. Use `requeue` for failed or skipped jobs. |
| `backfill_disabled` | The file is a backfill job and backfill is off, so no new caption would be made. |
| `no_generated_caption` | The sidecar has no record of an English caption that it published for this video. |
| `caption_edited_or_missing` | The caption was edited, replaced or deleted after the sidecar published it. |
| `other_caption_present` | Another caption, or another video with the same name, would block a new one. |
| `media_unavailable` | The video or its folder could not be read, or changed during the command. |

To apply, pause all subtitle work and wait for `status` to report `paused` with
no staged outputs.

```sh
docker compose exec -T stash-automation python -m subtitle_maintenance pause all
docker compose exec -T stash-automation python -m subtitle_maintenance status
docker compose exec -T stash-automation python -m subtitle_maintenance regenerate --file-id 123 --apply
docker compose exec -T stash-automation python -m subtitle_maintenance resume
```

The command backs up the SQLite database, saves the old caption in the state
database, removes its file, and queues the video. After you resume, the worker
detects the language again and generates a new caption. The video has no
generated caption until then, and Stash scans its folder to drop the old one. Backfill videos still wait for the configured
interval between requests.

To put the old caption back, pause all work again and use `restore-caption`. It
also previews unless you add `--apply`.

```sh
docker compose exec -T stash-automation python -m subtitle_maintenance restore-caption --file-id 123 --apply
```

A result of `staged` means the worker will publish the caption at its
next check, about 15 seconds later, even while paused. The caption being replaced is saved first, so
running the command again swaps the two. Restore never replaces an edited or
external caption. It also refuses with `video_changed` when the video's content
changed after the caption was saved, and with `no_saved_caption` when there is
nothing to restore.

## Remove invented subtitles

`remove-caption` removes captions that the sidecar generated and does not make
new ones. Like `regenerate`, it previews unless you add `--apply`, never touches
an edited or external caption, and needs all subtitle work paused to apply. It
backs up SQLite and saves each caption first, so `restore-caption` can put it
back.

```sh
docker compose exec -T stash-automation python -m subtitle_maintenance remove-caption --little-speech
docker compose exec -T stash-automation python -m subtitle_maintenance remove-caption --file-id 123
```

`--little-speech` measures each finished video and selects those under
`AUTOMATION_SUBTITLE_MIN_SPEECH_SECONDS`. This decodes the audio of every video
and can take a while in a large library. Add `--file-id` to limit it to certain
videos. With `--file-id` alone, the caption is removed whatever the video
contains.

Besides the reasons listed for `regenerate`, a video can be refused with:

| Reason | Meaning |
| --- | --- |
| `has_speech` | The video is not under the cutoff. |
| `not_transcribed` | No spoken language is recorded, so the caption may come from an embedded track. |
| `not_measured` | The audio could not be decoded. |

The job becomes `skipped` with the reason `little_speech` or `caption_removed`,
and Stash scans the folder to drop the caption. A video marked
`caption_removed` keeps that state when you rename it, unless its content changes.
One marked `little_speech` is measured again. The [Stash plugin](plugin.md) can
remove, restore, and regenerate the captions of one scene without a pause.

To make a caption again, use `requeue` with `--file-id`. A video under the cutoff is skipped again unless you lower the cutoff first.

## Troubleshooting

- Check `docker compose logs --tail 100 stash-automation` for the
  configured modes, watched roots, and job status.
- If cleanup is held, verify the media sentinel and watched directories
  inside the sidecar.
- If Stash restarts during a scan, cleanup, or identification, the sidecar
  submits the job again, up to four times in all. Interrupted scheduled
  maintenance waits for its next scheduled time.
- If you cancel an identify or generate job for a new scene in Stash, the
  sidecar does not submit it again. If the job fails, the sidecar tries four
  times in all. Identify the scene in Stash yourself if you still want a match.
- If Subgen cannot be reached, subtitle work that needs it tries again every
  five minutes and no video uses up an attempt. If a request breaks off after
  Subgen received it, Subgen may still be working, so the wait is five hours.
- If a database backup fails, the sidecar tries again after 15 minutes and once
  more after an hour, then waits for the next scheduled time. Other work goes on.
  Check the free space and permissions of the backup directory set in Stash. A
  failed backup can leave a copy named like `stash-go.sqlite.86.20261227_010000`
  beside the Stash database. Delete such copies, but not the database itself.
- An `attempted` scene normally
  means Identify finished, and the scene may still need a match. It can also
  mean the job was cancelled or given up. Check the sidecar log for
  `cancelled in Stash` or `giving up`.

## Report empty directories and leftovers

Set `AUTOMATION_DIRECTORY_REPORTS=1` on the sidecar to record observations
from the existing watcher. This also works in dry-run mode. Wait for the
directory to settle, then read the report.

```sh
docker compose exec -T stash-automation python -m directory_reports
```

Each JSON line records a directory, its finding and when it was observed
as Unix seconds. An `empty` finding means the directory had no entries.
A `leftovers` finding means a watched media file was removed or moved
and the directory now contains only other regular files. The watcher
updates reports after further events. It excludes watched roots and skips
directories with nested directories or special entries when reporting
leftovers.

The report covers events seen while tracking is enabled. It keeps past
observations in SQLite across restarts. Confirm the directory's current
contents before acting on a report. Reporting itself makes no changes
to media, subtitles or Stash.

### Review folders with leftover files

You can do this in the [Stash plugin](plugin.md#review-folders-with-leftover-files) or
with commands. The same limits apply to both.

```sh
docker compose exec -T stash-automation python -m directory_reports --leftovers
```

Each JSON line has a folder, its files, and a `fingerprint` of them. `reason` says why the
folder cannot be deleted now, and is `null` if it can.

To hide a folder until its files change, use `--keep`. `--kept` lists the hidden folders,
and `--show-again` puts one back.

```sh
docker compose exec -T stash-automation python -m directory_reports --keep '/media/library/example'
```

To delete the files, first name their watched directory in
`AUTOMATION_LEFTOVER_DELETE_ROOTS`. Then preview the folder, check the files, and repeat
the command with the fingerprint it showed.

```sh
docker compose exec -T stash-automation python -m directory_reports --delete '/media/library/example'
docker compose exec -T stash-automation python -m directory_reports --delete '/media/library/example' --confirm FINGERPRINT
```

This permanently deletes the files shown, and the folder if it is empty then. If the
files changed after the preview, nothing is deleted.

A folder must be unchanged for an hour first, or for the time you set in
`AUTOMATION_LEFTOVER_DELETE_WAIT_SECONDS`. To delete it sooner, check that nothing is
still being downloaded to it and add `--now` to the second command.

To see the last 500 deletions, newest first, run:

```sh
docker compose exec -T stash-automation python -m directory_reports --deleted-files
```

Each JSON line has the folder, the file names, and the start time as Unix seconds.
`removed` is the number of files that were deleted, in the order listed. It is `null`
if the deletion was interrupted.

### Find older empty directories

To find empty directories that predate tracking, run a one-time audit.

```sh
docker compose exec -T stash-automation python -m directory_reports --audit-empty
```

The audit checks the configured watched roots even when event reporting is
disabled. It excludes the roots themselves, skips symlinks and other
filesystem devices, and exits with an error if it cannot complete. Findings
are written to standard output only. The audit walks the directory tree once
on demand.

To review tracked empty directories after a grace period, run:

```sh
docker compose exec -T stash-automation python -m directory_reports --preview-cleanup
```

The preview uses a one-hour grace period by default. Change it with
`--grace-seconds`. It reopens each older empty report within the configured
media roots, checks the sentinel, and prints a `cleanup_candidate` only if the
directory still exists, is empty, and has no recent filesystem changes.
The preview reads the existing report and leaves directories and database
rows intact. A directory can be empty while a downloader still intends to use
it, so check the downloader before removing it.

## Automatic empty-directory cleanup

Set `AUTOMATION_EMPTY_DIRECTORY_CLEANUP=1` with `AUTOMATION_APPLY=1` to
enable cleanup of tracked empty directories. Set
`AUTOMATION_EMPTY_DIRECTORY_GRACE_SECONDS` to change the one-hour default.
Cleanup runs independently of subtitle cleanup and uses observations from the
shared watcher. Existing audit results and earlier reports without recorded
media removal are excluded.

After media removal, the watcher records the directory's identity and last
change. Cleanup requires a healthy media sentinel, an unchanged directory
beyond the grace period, and a successful nonrecursive empty-directory
removal. It protects watched roots and leaves any directory with contents in
place. A downloader may still intend to use an empty directory, so enable
this only where the downloader can tolerate a removed directory after its
media has been moved out or deleted.

Inspect the automatic cleanup queue with:

```sh
docker compose exec -T stash-automation python -m directory_reports --cleanup-queue
```

The first JSON line shows whether cleanup is enabled, whether the media
sentinel and roots are available, and the configured grace period. Subsequent
lines show directories waiting for the grace period, waiting for a retry, or
ready for a filesystem check. Timestamps are Unix seconds. A directory can
leave the queue if it changes before the worker checks it.

Read the most recent automatic empty-directory removals with:

```sh
docker compose exec -T stash-automation python -m directory_reports --cleanup-history
```

The sidecar stores up to 500 successful removals in SQLite and prints them
newest first. Each JSON line contains the directory and removal time in Unix
seconds. The history starts when this version is deployed and covers the
automatic empty-directory cleaner. Generated subtitle cleanup continues
to log its own actions.

With subtitle cleanup set to `srt`, the automatic directory cleaner can also
take over after the subtitle worker removes its last owned caption for
missing media. It confirms the folder is empty and unchanged, then waits the
normal directory grace period. With subtitle cleanup set to
`srt-and-directory`, the subtitle worker handles its own empty folder removal.
