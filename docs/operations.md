# Operations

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

## Container health

`docker compose ps` shows the image's Docker health check. After startup, the
sidecar records local progress while its watcher and any enabled subtitle
worker are alive. The check uses a heartbeat in writable `/tmp` and allows 10
minutes without progress. It runs independently of Stash and Subgen
availability.

## Troubleshooting

- Check `docker compose logs --tail 100 stash-automation` for the
  configured modes, watched roots, and job status.
- If cleanup is held, verify the media sentinel and watched directories
  inside the sidecar.
- Inspect the Stash task and logs before requeuing an `unknown` job. Stash
  database backups run synchronously. An `attempted` scene records that
  Identify finished and may still need a match.
