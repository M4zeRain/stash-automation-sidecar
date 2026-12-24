# Subtitle buttons design

Status: approved on 2026-12-24

## Why

Discarding a useless subtitle takes shell access and a pause of all subtitle
work. The maintainer wants to do it from the scene page, on desktop and phone.

## Goals

- Remove, restore, and regenerate a generated subtitle from the **Subtitles**
  section of a scene's **File Info** tab.
- Keep every safety rule of the maintenance commands.
- Keep a removed subtitle removed when its video is renamed.

Not included: pausing, resuming, or retrying jobs (4.10), actions on many files at
once, changes to subtitles that the sidecar did not write, and changes to
languages other than English.

## Approaches

| Approach | Trade-off |
| --- | --- |
| **A. The worker acts between videos (chosen)** | One part of the sidecar changes subtitles, and no pause is needed. A request can wait for a long transcription. |
| B. The API acts at once | Never waits, but two threads could change subtitles at the same time. |
| C. The API pauses all work first | Reuses the commands unchanged, but also waits, and a failure could leave work paused. |

## Behavior

```text
video.mp4    English, added 24 Dec 2026     [Remove] [Regenerate]
other.mp4    Skipped: subtitle removed      [Restore]
third.mp4    English, added 20 Dec 2026
             Will be removed after the current video   [Cancel]
```

- **Remove** acts without a confirmation. A copy is saved, so **Restore** undoes it.
- **Regenerate** asks first, because it uses compute and the video has no subtitle
  until the new one is ready. While the video's work is paused, the request waits
  and the old subtitle stays.
- **Restore** puts back the newest saved copy that differs from the current
  subtitle. If the video has a subtitle, the button says **Use previous**, and
  using it again swaps the two.
- A request that has not started can be cancelled.
- The sidecar decides which buttons a file gets, by running the commands' own
  checks without applying them. There are none in dry-run mode, while a request
  waits, or while the file is being processed.
- A failed request leaves the subtitle alone and shows its reason for one day.
- An action saves the old subtitle, but does not back up the whole database as the
  commands do.

## Sidecar

`POST /v1/requests` takes `{"file_id": "7", "action": "remove"}`, where the action
is `remove`, `restore`, `regenerate`, or `cancel`, and answers with the file's new
record, as `/v1/files` does. It uses the same key as the other paths and accepts
at most 1 KiB. An action that is not possible is refused with status 409 and the
reason, and nothing is stored. This is the only path that can write, and it only
writes to the new table.

`subtitle_requests` holds one request per file: action, time, the subtitle it was
made for, and for a failed
request its end time and reason. A new request replaces the earlier one. A finished
request is deleted in the same transaction that changes the queue, so a restart
does not repeat it. A request that was cancelled or replaced in the meantime is not
carried out. Older releases ignore the table, so a rollback needs no step. A
request that waited through one is dropped if the subtitle was replaced since.

The worker handles requests every 15 seconds before it claims a job. An error in one
request is recorded for that request and does not stop the others or the queue. If
the media storage is unavailable, or a renamed video has not been found again yet,
requests wait.

`/v1/files` adds two fields to each file: `actions`, and `request` with the action,
its reason if it failed, and what it waits for (`video`, `pause`, `media`, or `worker`). The
API version stays 1, because older plugins ignore the new fields and newer plugins
show no buttons without them.

## Renames

Stash keeps the file's ID when a video is renamed. If its size and modification
time are unchanged, a video whose subtitle was removed by choice keeps that state
under its new path. A finished video whose subtitles were all followed stays
finished. Any other video is still checked again, as today.

## Access

Anyone who can sign in to Stash can use the buttons. They can already delete the
video there, so this adds no new kind of access.

## Testing

- Unit tests for each action, each refusal, waiting, cancelling, a failing request,
  a restart between steps, a rename, authentication, and the size limit.
- A disposable Stash at desktop and phone width, with synthetic videos: each button,
  the confirmation, waiting, errors, keyboard use, and whether Stash drops and
  shows the subtitle in its player after a scan.
