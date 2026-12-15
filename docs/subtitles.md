# Automatic subtitles

The sidecar uses Subgen to detect the spoken language, transcribe English, or
translate other languages directly into English. It accepts matching existing
captions, including embedded captions. The worker publishes
`<video stem>.en.srt` alongside the original and submits a targeted Stash scan.
The original video is opened read-only.

## Setup

1. Provide a running Subgen instance with support for `POST /detect-language`
   and `POST /asr` with transcription, translation, and SRT output. Connect
   the sidecar to a Docker network that can resolve and reach Subgen. Keep the
   Stash network attached as well.
2. Follow the [media sentinel setup](configuration.md#storage-and-credentials).
   Allow writes to the watched media directories and
   check that its filesystem supports hard links. The sidecar also needs
   writable scratch space in `/tmp` for extracted audio.
3. Set `AUTOMATION_APPLY=1` and add `AUTOMATION_SUBTITLES: "1"` and
   `AUTOMATION_SUBGEN_URL` under the service's Compose `environment`. Verify
   host metrics and test caption discovery and playback in Stash with a new
   import before opting into backfill or cleanup.

## Queue and backfill

The worker processes one job at a time. Ready jobs are ordered by Stash file
import time, newest first. Existing-library backfill is off by default. When
enabled, it has a configurable minimum interval between inference submissions.
Ready new imports can run during that interval after the active job finishes.
Queue state and retries persist in SQLite.
New skips record a reason such as an existing caption, missing audio, or
no usable subtitle cues. Older skips may have no recorded reason.

Before submitting work, the sidecar checks host `MemAvailable` and memory PSI
`full avg60`. When llama.cpp's private `GET /props` route confirms a loaded
model, the lower memory threshold applies. An unknown model state uses the
sleeping-model threshold.

| Setting | Default | Purpose |
| --- | --- | --- |
| `AUTOMATION_SUBTITLES` | `0` | Enable discovery and, with apply mode, the subtitle worker. |
| `AUTOMATION_SUBGEN_URL` | `http://subgen:9000` | Internal Subgen base URL. |
| `AUTOMATION_SUBTITLE_BACKFILL` | `0` | Include media imported before the initial discovery baseline. |
| `AUTOMATION_SUBTITLE_BACKFILL_INTERVAL_SECONDS` | `900` | Minimum time between backfill inference submissions. |
| `AUTOMATION_SUBTITLE_LLAMA_PROPS_URL` | Empty | Optional private llama.cpp `GET /props` URL. |
| `AUTOMATION_SUBTITLE_MEMINFO` | `/proc/meminfo` | File exposing host `MemAvailable`. |
| `AUTOMATION_SUBTITLE_MEM_PRESSURE` | `/proc/pressure/memory` | File exposing host memory PSI. |
| `AUTOMATION_SUBTITLE_RAM_SLEEPING_GIB` | `15` | Minimum available RAM when llama.cpp is sleeping or its state is unknown. |
| `AUTOMATION_SUBTITLE_RAM_LOADED_GIB` | `8` | Minimum available RAM when llama.cpp is confirmed loaded. |
| `AUTOMATION_SUBTITLE_MAX_MEMORY_PSI` | `2` | Defer when memory PSI `full avg60` exceeds this percentage. |
| `AUTOMATION_SUBTITLE_ASR_TIMEOUT_SECONDS` | `18060` | Read timeout for Subgen inference. |
| `AUTOMATION_SUBTITLE_MAX_DURATION_SECONDS` | `14400` | Maximum video duration for automatic subtitles. |

## Generated subtitle cleanup

`AUTOMATION_SUBTITLE_CLEANUP` defaults to `off`. Once playback is verified, use
`srt` to remove tracked, unedited SRTs after their videos have been missing
for five minutes. Use `srt-and-directory` to also remove each immediate
directory if it is empty and below a watched root. When other entries remain,
the worker keeps the directory and logs why. Cleanup requires a healthy media
mount. Explicit values of `0` and `1` map to `off` and `srt-and-directory`.
