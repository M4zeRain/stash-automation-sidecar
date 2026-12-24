# Stash Automation Sidecar

A Docker sidecar for [Stash](https://stashapp.cc/) that watches media folders,
queues scans and scene identification, and can schedule library maintenance.
Optional [Subgen](docs/subtitles.md) integration generates English SRTs from
English or foreign-language speech. The sidecar has been verified with Stash
v0.32.0.

## Quick start

You need Docker Compose on Linux and a running Stash instance with an API key.
The sidecar and Stash must see the same media at the same container paths.

1. Copy the example and create a private directory for the API key.

   ```sh
   cp compose.example.yml compose.yml
   install -d -m 0700 secrets
   (umask 077; touch secrets/stash_api_key)
   ```

   Put the Stash API key in `secrets/stash_api_key`.

2. Create a local `.env` using your host media directory, Stash container media
   path, and existing Docker network. Use a Stash hostname the sidecar can
   resolve on that network.

   ```dotenv
   MEDIA_DIRECTORY=/path/to/media
   MEDIA_CONTAINER_PATH=/media/library
   STASH_NETWORK=stash
   STASH_URL=http://stash:9999/graphql
   ```

3. Validate the example, then build and start the sidecar.

   ```sh
   docker compose config --quiet
   docker compose up -d --build
   docker compose ps
   docker compose logs --tail 50 stash-automation
   ```

The example starts in dry-run mode with a read-only media bind. It reads Stash
and keeps its SQLite state in a Docker volume. After verifying the watcher,
set `AUTOMATION_APPLY=1` in `.env` and run `docker compose up -d` to enable the
scan and identification queue. Maintenance and subtitles are opt-in.

## Documentation

- [Configuration and media safety](docs/configuration.md)
- [Subtitle setup, backfill, and cleanup](docs/subtitles.md)
- [Stash plugin for status, the subtitle queue, scene subtitles, and leftover files](docs/plugin.md)
- [Maintenance, health checks, and troubleshooting](docs/operations.md)

## Alternatives

[Watchtower](https://github.com/kmarsh2311/watchtower) is a Stash plugin with
its own interface for watching folders, reviewing moved files, renaming, and
filing. It may suit you better if you want to manage your library from within
Stash. This sidecar runs unattended in its own container and focuses on scan
and identification queues, scheduled maintenance, and generated subtitles.
See the [Watchtower forum thread](https://discourse.stashapp.cc/t/watchtower/16357)
for setup help and discussion.

## Development

Install the requirements and FFmpeg, then run
`python -m unittest discover -s tests -v`. GitHub Actions also runs the suite in
the image with networking disabled. Release changes go through pull request
review and manual deployment.

The Dockerfile pins the Python base image by digest and installs Debian
packages from a dated Debian snapshot. APT verifies the snapshot signatures.
The build also installs the Python versions in `requirements.txt` and checks
their compatibility. Refresh these inputs through reviewed pull requests
and verify the container check.

## License

[BSD Zero Clause License (0BSD)](LICENSE).
