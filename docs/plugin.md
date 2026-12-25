# Stash plugin

The optional plugin shows the sidecar's status inside Stash and manages the
subtitle queue, generated subtitles, and folders with leftover files. The sidecar works
the same without it, and has [commands](operations.md#manage-it-without-the-plugin) for
the same tasks.

- **Top bar icon:** opens a panel with the current state. A dot means that the
  sidecar cannot be reached, reports a problem, or has failed subtitle jobs.
- **Page:** lists waiting, failed, skipped, finished, and unscheduled
  videos, with links to their scenes. Buttons pause and resume subtitle work and
  retry videos. A **Folders** view lists folders with leftover files.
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
2. Check that the sidecar's `environment` has `AUTOMATION_API_PORT: "9998"`, as in the
   example Compose file. Do not publish the port on the host.
3. In Stash, open **Settings > Plugins** and select **Add source** under **Available
   Plugins**. Enter these values and select **Confirm**.

   | Field | Value |
   | --- | --- |
   | **Name** | `Stash Automation` |
   | **Source URL** | `https://github.com/M4zeRain/stash-automation-sidecar/releases/latest/download/index.yml` |
   | **Local path** | `stash-automation-source` |

4. Open the new source, select **Stash Automation**, select **Install**, and reload the
   page.

If the sidecar is not reachable as `stash-automation`, or uses another port, set
**Sidecar address** in the plugin's settings.

To install without a source, copy the `plugin/stash-automation` folder from this
repository into the `plugins` folder next to Stash's `config.yml`. Then select **Reload
plugins** and reload the page. If you switch to the source later, delete that copy first,
because Stash would otherwise load the plugin twice.

## Manage the queue

Select the top bar icon, then **Open queue**. Changes to the queue take effect at
once.

| Button | What it does |
| --- | --- |
| **Pause** | Starts no new videos. A video that is being transcribed is finished first. |
| **Resume** | Ends any pause, including one set with the [maintenance command](operations.md). |
| **Retry** | Puts a failed or skipped video back in the queue with a fresh set of attempts. |
| **Retry all** | Does the same for every failed video, not only those on the page. |

A pause lasts until you resume, also after a restart. Stash scans, cleanup, and the
**Remove** and **Restore** buttons keep working. Resume before you
[roll out a new revision](operations.md), because the rollout refuses to start
during a pause.

A retried video returns to its place in the queue, newest import first, and waits
there while work is paused. A skipped video can be retried if the reason was an
existing subtitle, an unclear built-in subtitle, another video with the same name,
or a missing language. With too little speech, no audio, or no usable text the result
would be the same. If you removed the subtitle, **Restore** on the scene page brings
it back.

## Review folders with leftover files

When a video, audio file, or image is removed, other files can stay behind in its
folder. The **Folders** view on the same page lists these folders and their files. It
appears if [directory reports or automatic empty-directory cleanup](operations.md) is
on.

| Button | What it does |
| --- | --- |
| **Keep** | Hides the folder. It returns to the list if its files change. |
| **Show again** | Puts a folder from the **Kept** list back. |
| **Delete** | Asks first, then permanently deletes the files shown, and the folder if it is empty then. |
| **Delete now** | Does the same without waiting. It appears while the folder changed recently. |

Deleting is off until you name the watched directories where it is allowed:

```yaml
AUTOMATION_LEFTOVER_DELETE_ROOTS: /media/downloads
```

Separate several directories with colons. Leave out torrent directories, because a
torrent client can still manage the remaining files.

**Delete** appears once nothing in the folder has changed for an hour, so that a download
in progress is left alone. Set `AUTOMATION_LEFTOVER_DELETE_WAIT_SECONDS` to change the
wait, or to `0` for none. Before you use **Delete now**, check that nothing is still being
downloaded to the folder.

Nothing is deleted if the files changed after the page showed them, or if there are
more than 50. The sidecar never deletes subfolders, media files,
or a folder on another volume. To see what was deleted, use the
[directory report](operations.md).

The list covers what the sidecar saw while directory reports or cleanup was on. It
leaves out folders that have subfolders. A change shows up after a few minutes.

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
No buttons appear while the sidecar is in dry-run mode. A click saves the old
subtitle but, unlike the [maintenance commands](operations.md), does not back up
the whole database.

If a request fails, the reason is shown next to the file for a day. A request is
dropped if the subtitle was replaced after you made it.

If you rename an older video while [backfill](subtitles.md) is off, it can become
**Not scheduled**. Its subtitle stays, but turn on backfill to manage it again.

## Update or remove

Update the sidecar and the plugin together. In **Settings > Plugins**, select **Check
for updates**, select **Update**, and reload the page. To remove the plugin, select
**Uninstall** there and remove `AUTOMATION_API_PORT` from the sidecar.

If you copied the plugin yourself, replace or delete its folder instead, then select
**Reload plugins**.

## Access

Anyone who can sign in to Stash can see this information and use the buttons.
The plugin's script runs inside the Stash container, reads the API key from
Stash, and uses it to contact the sidecar. The key is not sent to the browser. It crosses the Docker
network unencrypted, as it does when the sidecar contacts Stash.

## Meaning of the states

| State | Meaning |
| --- | --- |
| Waiting | In the queue. Subtitle work may be paused, or waiting for free memory. |
| Failed | All attempts failed. Open **Details** for the error, or select **Retry**. |
| Skipped | No subtitle was needed or possible. The reason is shown. |
| Finished | The sidecar is done with the video. |
| Not scheduled | An older video that is only processed when [backfill](subtitles.md) is on. |
| Edited or missing now | The subtitle file changed after the sidecar wrote it. The sidecar no longer manages it. |
