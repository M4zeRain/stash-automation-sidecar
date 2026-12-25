# Stash Automation Sidecar

A Docker container that runs next to [Stash](https://stashapp.cc/) and does the
routine library work for you. It notices new videos, has Stash scan and identify
them, and can add English subtitles. It works on its own. An optional plugin adds
status and buttons inside Stash.

![The optional plugin's panel in Stash's top bar, showing the video being subtitled and what is waiting](docs/images/panel.png)

- **Scans new files soon after they arrive.** It watches your folders, waits until a
  download has settled, and scans only the folder that changed.
- **Identifies new scenes.** It generates the perceptual hash first, then runs
  Identify with the defaults you saved in Stash.
- **Adds English subtitles.** With [Subgen](https://github.com/McCloudS/subgen), it
  transcribes English and translates other languages. It skips videos that already have
  subtitles or contain hardly any speech, and renames its subtitles with the video.
- **Runs maintenance on a schedule.** Choose backups, full scans, generating, and cleanup.
- **Helps you tidy up.** It lists folders where only leftover files remain after a
  video is gone, and can delete them if you allow it.

It starts in dry-run mode, where it only reads from Stash. Subtitles, maintenance, and
anything that deletes are off until you turn them on.

## Install

You need Docker Compose on Linux, and Stash running in Docker. It has been tested with
Stash v0.32.1. The image runs on x86_64 and ARM64.

1. Create a folder with the example Compose file.

   ```sh
   mkdir stash-automation && cd stash-automation
   curl -fsSLo compose.yml https://raw.githubusercontent.com/M4zeRain/stash-automation-sidecar/main/compose.example.yml
   install -d -m 0700 secrets
   ```

2. In Stash, open **Settings > Security** and copy the API key. If there is none, set a
   username and password, then generate a key. Save it in `secrets/stash_api_key`.

3. Create a file named `.env` with your own values.

   ```dotenv
   # Your media folder on the host
   MEDIA_DIRECTORY=/path/to/media
   # Where that folder appears inside the Stash container
   MEDIA_CONTAINER_PATH=/media/library
   # The Docker network that Stash uses
   STASH_NETWORK=stash
   # Stash's container name or service name on that network, and the port Stash uses
   # inside its container (9999 unless you changed it)
   STASH_URL=http://stash:9999/graphql
   ```

   If Stash's container is named `stash`, this shows its networks and folders:

   ```sh
   docker inspect stash --format '{{json .NetworkSettings.Networks}} {{json .Mounts}}'
   ```

4. Start it and read the log.

   ```sh
   docker compose up -d
   docker compose logs -f
   ```

   `Baseline complete` with the number of scenes in your library means that it works. If
   something is wrong, the log says [what to check](docs/operations.md#first-start).

5. In Stash, turn on **Advanced mode** in **Settings**, open **Tasks > Identify…**,
   choose your sources, and select **Set as default**. New scenes wait to be identified
   until you do.

6. Add `AUTOMATION_APPLY=1` to `.env` and run `docker compose up -d` again. New files
   are now scanned and identified.

That is all it needs to run. You can check on it and manage it with
[commands](docs/operations.md#manage-it-without-the-plugin), or add the plugin.

## Add the plugin (optional)

The plugin puts the same controls inside Stash.

1. In Stash, open **Settings > Plugins** and select **Add source** under **Available
   Plugins**. Enter these values and select **Confirm**.

   | Field | Value |
   | --- | --- |
   | **Name** | `Stash Automation` |
   | **Source URL** | `https://github.com/M4zeRain/stash-automation-sidecar/releases/latest/download/index.yml` |
   | **Local path** | `stash-automation-source` |

2. Open the new source, select **Stash Automation**, and select **Install**.
3. Reload the page. A subtitle icon appears in the top bar.

You can see the subtitles of each scene and remove, restore, or regenerate them.

![A scene's File Info tab with its subtitle and the Remove and Regenerate buttons](docs/images/scene.png)

You can also pause the subtitle queue, retry failed videos, and review leftover files.

![The subtitle queue, with one video in progress and others waiting](docs/images/queue.png)

![A folder where only leftover files remain, with the Keep and Delete buttons](docs/images/folders.png)

See the [plugin guide](docs/plugin.md) for each button and for who can use them.

## Add subtitles

Subtitles need a running Subgen container and write access to your media folder. Follow
the [subtitle setup](docs/subtitles.md#setup).

## Update

```sh
docker compose pull
docker compose up -d
```

If you use the plugin, also select **Check for updates** and **Update** in
**Settings > Plugins** in Stash.

To stay on one version, set `SIDECAR_VERSION` in `.env` to a version from the
[releases page](https://github.com/M4zeRain/stash-automation-sidecar/releases), without
the `v`.

## Documentation

| Guide | What it covers |
| --- | --- |
| [Configuration](docs/configuration.md) | Settings, several media folders, and media safety |
| [Subtitles](docs/subtitles.md) | Setup, older videos, embedded subtitles, and cleanup |
| [Stash plugin](docs/plugin.md) | The optional buttons for the queue, scene subtitles, and leftover files |
| [Operations](docs/operations.md) | Schedules, troubleshooting, and maintenance commands |

## How it compares

| | This sidecar | [Watchtower](https://github.com/kmarsh2311/watchtower) | [FileMonitor](https://github.com/stashapp/CommunityScripts/tree/main/plugins/FileMonitor) | Stash alone |
| --- | --- | --- | --- | --- |
| Finds new files by | File events | File events | File events | Scans that you start |
| Install | Container, plus an optional plugin | Plugin only | Plugin and Python packages | Nothing |
| Stash in Docker | Made for it | See its documentation | Runs on the host, outside the container | Yes |
| Identifies new scenes | Yes | No such feature listed | No such feature listed | When you start it |
| Creates subtitles | Yes, with Subgen | No | No | No |
| Renames and files videos | No | Yes | No | No |

**Where it is strong**

- **Little work while nothing happens.** Linux reports file changes through inotify, so
  the sidecar does not keep searching your folders. It scans only the folder that changed,
  plus a full catch-up scan every six hours that you can
  [adjust](docs/configuration.md).
- **Runs by itself.** Docker starts it again after a restart, and its queue is kept.
- **Separate from Stash.** It installs nothing in the Stash container, apart from the
  optional plugin.

**Where it is weak**

- **It needs Docker on Linux.** That is convenient if Stash already runs in Docker, and
  extra work if it does not.
- **Setup happens outside Stash.** The sidecar is a container, and buttons inside Stash
  need the optional plugin as well. Watchtower is a single plugin that you install in
  Stash.
- **It does not rename or file videos.** Choose Watchtower if you want that, or if you want to
  manage your library from within Stash. See its
  [forum thread](https://discourse.stashapp.cc/t/watchtower/16357).

This project began as a replacement for FileMonitor, which was complicated to set up
and use alongside Stash in Docker. It is also built this way because a large part of
my library is torrents, with files that I don't want to modify, for seeding.

## Development

This project was developed with extensive assistance from AI.

Install the requirements and FFmpeg, then run
`python -m unittest discover -s tests -v`. GitHub Actions also runs the suite in
the image with networking disabled. To run your own build, use
`docker build -t stash-automation-sidecar .` and set that name as the `image` in
`compose.yml`.

The Dockerfile pins the Python base image by digest and installs Debian
packages from a dated Debian snapshot. APT verifies the snapshot signatures.
The build also installs the Python versions in `requirements.txt` and checks
their compatibility. Refresh these inputs through reviewed pull requests
and verify the container check.

## License

[BSD Zero Clause License (0BSD)](LICENSE).
