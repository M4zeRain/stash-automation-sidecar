# Folder review design

Status: approved on 2026-12-25

## Why

When a video is deleted, other files can stay behind in its folder, such as text files,
subtitles from elsewhere, or a leftover download part. The sidecar already records these
folders, but only a command on the host shows them. The maintainer wants to review them
in Stash, on desktop and phone.

## Goals

- Show folders with leftover files, and the files in them.
- Hide a folder whose files should stay.
- Delete the leftover files of one folder, where the operator has allowed it.

Not included: automatic deletion, deleting several folders at once, folders with
subfolders, and folders whose video was removed while the sidecar was not watching.

## Approaches

| Approach | Trade-off |
| --- | --- |
| A. List and Keep only | Cannot delete anything, but each cleanup still needs another tool. |
| **B. List, Keep, and Delete in allowed locations (chosen)** | Finishes the job in one place. Deleting is permanent, so it is off until the operator names the locations, and it is confirmed for each folder. Without the setting this is the same as A. |
| C. Move the files to a trash folder | Can be undone, but the trash needs its own storage, expiry, and restore page, and it frees no space until it is emptied. |

## Behavior

A second view on the plugin page, next to the subtitle queue:

```text
Stash Automation   Running   Version 4.11           [Pause]

[Subtitles]  [Folders 3]

[To review 3]  [Kept 1]

Example download
/media/external/misc/Example download · last change 24 Dec, 21:10
  notes.txt      2 KB
  cover.nfo      1 KB
                                          [Keep]  [Delete 2 files]

Delete 2 files and the folder "Example download"?
This cannot be undone.                    [Delete]  [Cancel]
```

- A folder is listed when a video, audio, or image file was removed from it and only
  other files remain. The files are read when the page asks for them.
- **Keep** hides the folder. It returns to the list if its files change, also while the
  sidecar is stopped: at startup it looks once at every folder on the list. The **Kept**
  view has **Show again**.
- **Delete** asks for confirmation in the row, then removes exactly the files that were
  shown, and the folder if it is empty afterwards.
- In a location that is not allowed, there is no Delete button and the row says why.
- The view appears only if directory reports or automatic empty-directory cleanup is on.
  Dry-run mode shows the list without buttons.

## Settings

`AUTOMATION_LEFTOVER_DELETE_ROOTS` is a colon-separated list of watched directories where
Delete is offered. It is empty by default. A path that is not a watched directory is
logged as an error and ignored. Leave out torrent directories, because a torrent client
can still manage the remaining files.

## Safety

The browser sends the folder path and a fingerprint of the files it showed: each name,
size, change time, and inode. The sidecar deletes only if all of these hold:

- The folder is in its own record of leftover folders and below an allowed directory.
- The media sentinel is present, and the path has no symlinks or other volumes.
- The folder still has only regular files that are not media, and the fingerprint matches.
- Neither the folder nor a file in it has changed for an hour, so a download in progress
  is left alone. This uses the change time that the file system sets itself, because
  downloaders often set an older modification time.

It checks each file again just before removing it, never enters subfolders, and removes
the folder with a call that fails if anything is left. If something fails partway, it
stops, reports what was removed, and the row shows what remains. Each deletion is logged
and kept in a history of the last 500, with the file names. The names are stored before
the deletion starts. `python -m directory_reports --deleted-files` shows the history.

## Sidecar

- `GET /v1/folders?view=review|kept&limit=&offset=` returns the folders, their files (at
  most 50 for each folder, with the total), the fingerprint, and whether Delete is
  offered or why not. A folder with more than 50 files gets no Delete button.
- `POST /v1/folders` takes `{"path", "fingerprint", "action"}`, where the action is
  `keep`, `show`, or `delete`. A changed folder gives status 409, and the page reloads it.
- `/v1/status` adds the number of folders to review. The API version stays 1.
- The API carries out the action at once, as for the queue buttons. A deletion takes the
  same lock as automatic empty-directory cleanup.
- Kept folders and the history are new tables in the existing database. Older sidecar
  versions ignore them, so a rollback needs no change.

There is no new polling. The list comes from what the file watcher already recorded, and
files are read only when someone opens the view.

## Access

Anyone who can sign in to Stash can use the buttons. They can already delete videos there.

## Testing

- Unit tests for each refusal above, a file added or replaced between showing and
  deleting, a failure partway, symlinks, a missing sentinel, and hiding and showing again.
- A disposable Stash at desktop and phone width with synthetic files: each button, the
  confirmation, keyboard use, and an outage during a click.
