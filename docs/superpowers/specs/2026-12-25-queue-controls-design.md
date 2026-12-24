# Queue controls design

Status: proposed on 2026-12-25

## Why

Pausing subtitle work and retrying a failed video take shell access. The maintainer
wants to do both from the queue page, on desktop and phone.

## Goals

- Pause and resume subtitle work from the queue page.
- Retry one failed video, or all of them.
- Retry a skipped video when its reason can have changed.

Not included: a timed pause, pausing only older videos, reordering the queue,
stopping a transcription that is running, and overriding the speech check.

## Approaches

| Approach | Trade-off |
| --- | --- |
| **A. The API changes the queue at once (recommended)** | The buttons answer immediately, also during a long transcription. Each change is one transaction that never touches a running job or a file. |
| B. The worker carries out requests, as for the subtitle buttons | One path for every change, but a pause could wait for hours behind a transcription, which defeats its purpose. |
| C. Reuse the maintenance command's requeue | It needs a full pause and an idle worker first, so one retry would stop all work. |

## Behavior

```text
Stash Automation   Running   Version 4.10           [Pause]
Stash Automation   Paused    Version 4.10           [Resume]

Waiting 3   Failed 2   Skipped 46   Finished 306

[Retry all 2]
video.mp4   Failed   > Details                      [Retry]
```

- **Pause** stops new videos from starting. A video that is being transcribed is
  finished first, and the page says so. The pause lasts until someone resumes it,
  also after a restart. Scans, cleanup, and the Remove and Restore buttons keep working.
- **Resume** ends any pause, including one for older videos that was set with the
  maintenance command.
- **Retry** puts a failed video back in the queue with a fresh set of attempts, in its
  normal place: newest imports first. While work is paused, it waits there.
- **Retry all** does the same for every failed video, not only those on the page.
- A skipped video gets **Retry** if an existing subtitle, an unclear built-in
  subtitle, a shared file name, or a missing language was the reason. It gets none for
  no audio, no usable text, or too little speech, because the result would be the same,
  and none for a subtitle that was removed, because the scene page can restore it.
- No button asks for confirmation. Nothing is deleted, and a pause is undone with one
  click.
- There are no buttons in dry-run mode or while subtitles are turned off.

## Sidecar

`POST /v1/pause` takes `{"paused": true}` or `{"paused": false}` and answers with the
status, as `/v1/status` does. It writes the same setting as the maintenance command.

`POST /v1/retry` takes `{"file_id": "7"}` or `{"all_failed": true}` and answers with the
number of videos put back in the queue. The update checks each video's state again in
its own transaction, so a second click or a stale page changes nothing. It leaves a
video alone while a subtitle request for it waits, or if it is an older video and
backfill is off. If one chosen video cannot be retried, the answer is status 409 with
the reason.

`/v1/status` adds `manage`, and `/v1/jobs` adds `retry` to each job and `retryable` to the
answer, so the sidecar decides which buttons appear. The API version stays 1, because
older plugins ignore new fields and newer plugins show no buttons without them.

## Rollouts

`rollout.sh` pauses work itself and refuses to start if work is already paused. That
stays, so resume before a rollout. If someone resumes during a rollout, it keeps
waiting for idle work and stops after its time limit without changing anything.

## Access

Anyone who can sign in to Stash can use the buttons, as with the subtitle buttons.

## Testing

- Unit tests for each request and refusal, a pause during a transcription, a retry
  while paused, a repeated retry, every skip reason, authentication, and the size limit.
- A disposable Stash at desktop and phone width: each button, keyboard use, an outage
  during a click, and a themed top bar.
