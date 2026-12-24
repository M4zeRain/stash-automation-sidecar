# Stash plugin

The optional plugin shows the sidecar's status inside Stash and manages
generated subtitles. The sidecar works the same without it.

- **Top bar icon:** opens a panel with the current state. A dot means that the
  sidecar cannot be reached, reports a problem, or has failed subtitle jobs.
- **Queue page:** lists waiting, failed, skipped, finished, and unscheduled
  videos, with links to their scenes.
- **Scenes:** the **File Info** tab shows the subtitles the sidecar added to each
  file, or why it added none. Buttons remove, restore, or regenerate them.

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

## Manage a scene's subtitles

Open the scene's **File Info** tab. Each file shows only the buttons that are
possible now. They manage the English subtitle. If the sidecar also
[extracted other languages](subtitles.md), those are listed but not changed.

| Button | What it does |
| --- | --- |
| **Remove** | Saves a copy, removes the subtitle, and does not make a new one. It stays removed if you rename the video. |
| **Restore** | Puts the newest saved copy back. |
| **Regenerate** | Asks first, then saves a copy, removes the subtitle, and queues the video for a new one. The video has no subtitle until then. |
| **Use previous** | Swaps the current subtitle for the newest other copy. |
| **Cancel** | Drops a request that has not started. |

The sidecar carries out requests between videos, usually within 15 seconds. If it
is transcribing, they wait until that video is done. **Regenerate** also waits
while subtitle work is paused, and the old subtitle stays until then.

A video that you regenerate returns to its place in the queue, newest import first.
An older one also waits for the [backfill interval](subtitles.md), so during a long
backfill it can be without a subtitle for days. It can also end without a new
subtitle, for example if it has too little speech. **Restore** brings the old one
back in both cases.

Stash updates its player after it scans the folder, so reload the page a minute or
two later. The buttons never touch a subtitle that you edited or added yourself.
They do not appear while the sidecar is in dry-run mode. A click saves the old
subtitle but, unlike the [maintenance commands](operations.md), does not back up
the whole database.

If a request fails, the reason is shown next to the file for a day. A request is
dropped if the subtitle was replaced after you made it.

If you rename an older video while [backfill](subtitles.md) is off, it can become
**Not scheduled**. Its subtitle stays, but turn on backfill to manage it again.

## Update or remove

Update the sidecar and the plugin together. Replace the plugin folder, select
**Reload plugins**, and reload the page. To remove the plugin, delete its folder,
select **Reload plugins**, and remove `AUTOMATION_API_PORT` from the sidecar.

## Access

Anyone who can sign in to Stash can see this information and use the buttons.
The plugin's script runs inside the Stash container, reads the API key from
Stash, and uses it to contact the sidecar. The key is not sent to the browser. It crosses the Docker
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
