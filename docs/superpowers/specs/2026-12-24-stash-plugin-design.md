# Stash plugin design

Status: draft for approval

## Why

Managing the sidecar takes shell access to its container. The maintainer runs
Stash from its web interface, on desktop and phone, and wants to see and manage
subtitles there: mainly to discard useless ones without the command line, and
to see what the sidecar is spending compute on.

## Goals

- Show sidecar health and the subtitle queue inside Stash.
- Show the subtitle state of each video file on its scene page.
- Prove the connection between Stash and the sidecar before anything can be
  changed through it.
- Work on a phone-sized screen as well as on a desktop.

## Non-goals for the first release

- Buttons that change anything. They follow in the next release.
- Support in Stash's Android clients. Plugins only run in the web interface.
- Publishing the plugin in a Stash plugin index.
- Showing Stash's own jobs, or directory cleanup reports.

## What would make it a failure

- The sidecar needs the plugin, or stops working because of it.
- The plugin breaks or noticeably slows a Stash page.
- It adds a port on the host, a second password, or constant background polling.

## Releases

| Release | Contents |
| --- | --- |
| 4.8 | Read-only: top bar icon and panel, queue page, scene section |
| 4.9 | Remove, restore, and regenerate buttons in the scene section |
| 4.10 | Pause, resume, and retry on the queue page |
| Later | Review folders with leftover files |

This document specifies 4.8. The section "Direction for later releases" records
decisions that 4.8 must not block. Each later release gets its own design.

## Approaches

| Approach | Trade-off |
| --- | --- |
| **A. Through Stash (chosen)** | The browser calls Stash, which runs a plugin script that calls the sidecar over their shared Docker network. No new address or login, but each call starts a Python process in the Stash container. |
| B. Browser to sidecar | Faster calls, but the sidecar would need its own proxy address, login, and content security policy entry. |
| C. Stash tags | Would work in every client, but cannot show the queue or status, and adds tags to the library. |

For the scene section, the File Info tab was chosen over the Edit tab and a new
tab. Subtitles belong to files, a scene can have several files, and
`SceneFileInfoPanel` is an official extension point. The edit form waits for
**Save**, which would conflict with buttons that act immediately, and it has no
extension point of its own.

## How a request travels

```text
browser
  -> Stash GraphQL: runPluginOperation(plugin_id, args)
    -> plugin script (python3, "raw" interface, inside the Stash container)
      -> sidecar HTTP API on the shared Docker network
        -> read-only SQLite connection to the state database
        -> for the scene section, a read-only check of the caption files
```

Stash 0.32 provides `runPluginOperation`, which returns the script's output to
the caller. The official Stash image includes `python3`. Existing community
plugins already use this route.

## Sidecar API

- A small HTTP server from Python's standard library, in its own thread and its
  own module. No new dependency.
- Off by default. `AUTOMATION_API_PORT` turns it on and sets the port. The
  documentation uses `9998`. The port is never published on the host.
- An invalid port, a port in use, or a crash in this thread is logged and must
  not stop scans, subtitle work, or the Docker health check.
- Only `GET`. Each request opens its own read-only database connection, and
  responses are JSON. At most 8 connections are served at once, and each is closed
  after 10 seconds, so a client cannot use up the sidecar's threads or files.
- Subtitles can be disabled, and the subtitle tables may not exist yet or may come
  from an older release. These cases return a normal response, and every response
  says whether subtitles are enabled.

| Path | Returns |
| --- | --- |
| `/v1/status` | API version, sidecar version, dry-run or apply mode, health check result, whether subtitles are enabled, pause scope and state, the file being processed, any Subgen hold, and job counts by state |
| `/v1/jobs?state=S&limit=N&offset=N` | Listed jobs in one state, newest import first, and the total. At most 100 per call |
| `/v1/files?id=ID&id=ID` | The job and captions of up to 20 Stash file IDs. Unknown IDs are returned as `not_monitored` |

A job contains the file ID, path, state, new import or backfill, attempts, skip
reason, last error, detected language, retry time, and when its newest caption
was written. A file adds a list of its captions from the sidecar, because one
video can have several, and whether an earlier copy is saved.

The command-line reports and the API share the same queries. The existing
command-line output does not change, and neither does the database. Rolling back
to 4.7 therefore needs no extra step.

### Job states

The states match the queue, with one addition. The queue lists every monitored
video as pending, even when backfill is off and older videos will never be
processed. Those are reported as `not_scheduled`, not as waiting. A pause does
not change a job's state, because the status already shows the pause.

### Captions

- **Date:** the sidecar already records when it wrote each caption file. It keeps
  that date when a video is renamed, and it is known for existing captions too.
  Restoring a caption writes it again and gives it a new date.
- **Origin:** the queue does not reliably record whether a caption was
  transcribed or extracted from the video, so the interface does not say.
- **State:** `/v1/files` compares each caption with the file on disk, using the
  same ownership check as the maintenance commands. It reports `present`,
  `changed_or_missing`, or `unavailable` when the media storage is not mounted.
  This way 4.9 offers buttons only where they will work. `/v1/jobs` uses only
  the database, so that long lists do not read media storage.

## Authentication

Both sides can already get the Stash API key, so it is the shared secret:

- The sidecar reads it from `/run/secrets/stash_api_key`, as it does today.
- The plugin script asks Stash for it, using the session that Stash passes to
  every plugin. It is never sent to the browser, logged, or put in a plugin
  setting.
- The script sends it in the `ApiKey` header. The sidecar compares it in
  constant time, reads the file again for each request so that a changed key
  works without a restart, and rejects every request if the file is empty.

Anyone who can sign in to Stash can already read this key and delete media, so
the plugin does not give them more access. The key crosses the Docker network
unencrypted, as it already does when the sidecar calls Stash.

The script accepts only a fixed list of operations and builds the request
itself, so the browser cannot choose a path. It does not follow redirects,
ignores proxy settings, and gives up after 10 seconds.

## Plugin

The plugin lives in `plugin/stash-automation/` in this repository: one
configuration file, one Python script that uses only the standard library, one
JavaScript file, and one stylesheet. There is no build step. It uses the React
and Bootstrap libraries that Stash provides.

It has one setting, the sidecar address, which defaults to
`http://stash-automation:9998`.

### Top bar icon

An icon among Stash's utility buttons, added through `MainNavBar.UtilityItems`.
Tapping or clicking it opens a panel, so it does not depend on hovering.

```text
+ Stash Automation -------- Running +
| Subtitles   Working on video.mp4  |
| Waiting     2                     |
| Failed      1                     |
| [ Open queue ]                    |
+-----------------------------------+
```

The icon gets a dot when the sidecar cannot be reached, reports a health
problem, or has failed jobs. The dot's meaning is also in the icon's label.
Status is checked on page load, when the panel opens, and every 15 seconds only
while the panel or queue page is visible. Stash draws its utility buttons twice,
once for the collapsed menu, so both copies must share one check.

### Queue page

At `/stash-automation`. It shows the status summary, then jobs filtered by
Waiting, Failed, Skipped, Finished, or Not scheduled, 50 at a time. Waiting is
the default, with the running job above it. Each row shows the file name, linked to its scene,
the result in plain words, and the caption's date if it has one. The browser looks up scenes
from Stash by file ID.

### Scene section

A **Subtitles** section in the File Info tab, with one entry per video file:

```text
Subtitles
video.mp4    English, added 24 Dec
other.mp4    Skipped: too little speech
third.mp4    Not monitored by Stash Automation
```

It loads when the tab is opened, not with every scene page. Stash builds this tab
in the background with the page, so the section must detect when it is visible.

### Wording and errors

Known skip reasons and states are shown in plain words. An unknown value is
shown as it is, so a newer sidecar still works with an older plugin. Raw errors
are available as details under a short message.

| Situation | Message |
| --- | --- |
| Sidecar unreachable | Cannot reach Stash Automation. Check that it is running and that the address in the plugin settings is correct. |
| Key rejected | Stash Automation did not accept the Stash API key. Check the key file used by the sidecar. |
| No API key in Stash | Create an API key in Stash under Settings > Security, and give it to the sidecar. |
| Different API version | The plugin and the sidecar do not match. Update both to the same release. |

If a Stash interface the plugin relies on is missing, the plugin leaves that
part out, logs it to the browser console, and leaves the page working.

## Installing and updating

The release bundle includes the plugin folder and covers it with its checksums.
The operator copies it to Stash's `plugins` folder, selects **Reload plugins**,
and sets `AUTOMATION_API_PORT` on the sidecar. The rollout script does not touch
Stash's files. The documentation covers installing, updating, and removing it,
and recommends pinning the Stash version, because Stash marks its plugin
interface as experimental.

## Testing

- First, in a disposable Stash 0.32: confirm that a plugin session can read the
  API key and that files can be looked up by ID. If either fails, the design
  needs a change before anything else is built.
- API: authentication, an empty or changed key, limits, missing tables, disabled
  subtitles, videos that are not scheduled, several captions on one file, edited,
  missing and unavailable captions, a busy port, and a check that no request can
  write to the database or media.
- Plugin script: run as a real process against local fake Stash and sidecar
  servers, covering every message in the table above and confirming that the key
  is never in its output.
- CI: the tests above, plus a syntax check of the JavaScript.
- Interface: before release, a disposable Stash 0.32 on the development machine,
  with synthetic videos and a disposable state database, checked in a browser at
  desktop and phone width. It never uses the live Stash, its key, or its media.
- After rollout, the maintainer confirms the icon, page, and scene section in the
  live Stash.

## Direction for later releases

- **The worker runs the actions.** A button stores a request, and the subtitle
  worker carries it out between jobs. No pause is needed, and actions cannot
  collide with a running job. The interface shows the request as waiting until
  then. The command-line actions keep their current safeguards.
- **Actions go by file ID**, and use the existing rules: edited captions and
  captions from elsewhere are never touched, and the old copy is saved first.
- **A removal survives a rename.** Today a renamed video is treated as new and
  can get its subtitle back.
- **Changes use `POST`** and the same key.

## Left to the builder

Module and function names, exact JSON field names, the icon, the styling, and
how the JavaScript is organized.
