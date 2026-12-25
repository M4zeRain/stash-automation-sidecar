# Configuration

Set application options in the `environment` section of your local Compose
file. The [example](../compose.example.yml) also reads `STASH_URL` and
`AUTOMATION_APPLY` from `.env`. `SIDECAR_VERSION` there selects the image version, and
defaults to `latest`. The example variables `MEDIA_DIRECTORY`,
`MEDIA_CONTAINER_PATH`, and `STASH_NETWORK` configure the Compose mounts and
network.

| Setting | Default | Purpose |
| --- | --- | --- |
| `STASH_URL` | `http://stash:9999/graphql` | Stash GraphQL address reachable from the sidecar. |
| `AUTOMATION_APPLY` | `0` | Enable Stash mutations and allow an enabled subtitle worker to run. At `0`, the sidecar still reads Stash and maintains its local queue. |
| `AUTOMATION_MEDIA_ROOTS` | `/media/library` | Colon-separated absolute directories inside both containers. |
| `AUTOMATION_MEDIA_SENTINEL` | `.stash-automation-volume-ok` inside the first media root | Absolute path to a marker on the expected media volume. |
| `AUTOMATION_RESCAN_SECONDS` | `21600` | Interval between root scans that recover changes missed by the watcher. |
| `AUTOMATION_CLEAN_MODE` | `off` | Hold Stash Clean, request a Stash dry run, or apply cleanup using `off`, `dry-run`, or `apply`. |
| `AUTOMATION_GENERATED_CLEAN_MODE` | `off` | Control scheduled Stash generated-content cleanup separately with `off`, `dry-run`, or `apply`. |

## Status API

Only the optional [Stash plugin](plugin.md) needs this. Set `AUTOMATION_API_PORT`, for
example to `9998`, to let it read the sidecar's status, change the subtitle queue, and review folders with leftover
files. The example turns it on. Without the setting it is off. The API requires the Stash API key in the `ApiKey` header.
In dry-run mode it only reads. Keep the port on the Docker network that the sidecar
shares with Stash, and do not publish it on the host.

`AUTOMATION_LEFTOVER_DELETE_ROOTS` lists the watched directories, separated by colons,
where you may delete leftover files with the [plugin](plugin.md) or a
[command](operations.md#review-folders-with-leftover-files). It is empty by default, so
nothing can be deleted. `AUTOMATION_LEFTOVER_DELETE_WAIT_SECONDS` sets how long a folder
must be unchanged first. The default is `3600`, and `0` means no wait.

## Storage and credentials

- Mount the API key at `/run/secrets/stash_api_key`. The example uses a
  Compose file-backed secret.
- Keep `/config` writable and persistent. When upgrading an existing deployment,
  reuse the mount containing its `/config/state.db` and retain the API key
  mount.
- Mount each watched directory at the same absolute path Stash uses for
  that content. For multiple roots, add the corresponding media binds and list
  the target paths in `AUTOMATION_MEDIA_ROOTS`.
- Create the media sentinel on the expected mounted filesystem before enabling
  subtitles or applied cleanup. With the default location, create
  `.stash-automation-volume-ok` inside the host media directory once you have
  confirmed it is the mounted media volume. Keep the sentinel on media storage.
- Verify that filesystem events from your downloaders are visible inside the
  sidecar. The project has been tested with ext4 and uses Linux inotify.

Stash database cleanup is scoped to affected watched directories or to the
watched roots for scheduled cleanup. It removes missing-file references from
Stash. Generated-content cleanup is a separate Stash operation. The sidecar
needs a healthy media mount for applied cleanup, and subtitle file cleanup has
its own [eligibility checks](subtitles.md#generated-subtitle-cleanup).
