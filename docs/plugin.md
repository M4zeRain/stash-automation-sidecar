# Stash plugin

The optional plugin shows the sidecar's status inside Stash. It cannot change
anything yet, and the sidecar works the same without it.

- **Top bar icon:** opens a panel with the current state. A dot means that the
  sidecar cannot be reached, reports a problem, or has failed subtitle jobs.
- **Queue page:** lists waiting, failed, skipped, finished, and unscheduled
  videos, with links to their scenes.
- **Scenes:** the **File Info** tab shows the subtitles the sidecar added to each
  file, or why it added none.

Plugins work in Stash's web interface, not in Android clients. The plugin was
tested with Stash v0.32.1. Stash calls its plugin interface experimental, so pin
the Stash image to a version and check the plugin after an update.

## Install

You need Stash's official Docker image, or another setup where Stash can run
`python3`. Stash and the sidecar must share a Docker network.

1. In Stash, open **Settings > Security** and check that an API key exists. The
   sidecar must use the same key.
2. Set `AUTOMATION_API_PORT: "9998"` in the sidecar's `environment` and recreate
   its container. Do not publish the port on the host.
3. Copy the `plugin/stash-automation` folder from this repository or the release
   bundle into the `plugins` folder next to Stash's `config.yml`.
4. In Stash, open **Settings > Plugins**, select **Reload plugins**, and reload
   the page.

If the sidecar is not reachable as `stash-automation`, or uses another port, set
**Sidecar address** in the plugin's settings.

## Update or remove

Update the sidecar and the plugin together. Replace the plugin folder, select
**Reload plugins**, and reload the page. To remove the plugin, delete its folder,
select **Reload plugins**, and remove `AUTOMATION_API_PORT` from the sidecar.

## Access

Anyone who can sign in to Stash can see this information. The plugin's script
runs inside the Stash container, reads the API key from Stash, and uses it to
contact the sidecar. The key is not sent to the browser. It crosses the Docker
network unencrypted, as it does when the sidecar contacts Stash.

## Meaning of the states

| State | Meaning |
| --- | --- |
| Waiting | In the queue. Subtitle work may be paused, or waiting for free memory. |
| Failed | All attempts failed. Open **Details** for the error. |
| Skipped | No subtitle was needed or possible. The reason is shown. |
| Finished | The sidecar is done with the video. |
| Not scheduled | An older video that is only processed when [backfill](subtitles.md) is on. |
| Edited or missing now | The subtitle file changed after the sidecar wrote it. The sidecar no longer manages it. |
