# Automatic subtitles

The sidecar uses Subgen to detect the spoken language, transcribe English, or
translate other languages directly into English. It accepts matching existing
captions, including embedded captions. The worker publishes
`<video stem>.en.srt` alongside the original and submits a targeted Stash scan.
The original video is opened read-only.

## Setup

1. Run [Subgen](https://github.com/McCloudS/subgen) in Docker, on a network that the
   sidecar also uses. The sidecar sends it audio, so Subgen needs no access to your media.
2. Create an empty marker file in your media folder on the host. The sidecar writes and
   removes subtitles only while it can see this file, so an unmounted disk is not mistaken
   for an empty library.

   ```sh
   touch /path/to/media/.stash-automation-volume-ok
   ```

3. In the sidecar's `compose.yml`, change `read_only: true` to `read_only: false` on the
   media bind. Leave the other `read_only: true`, near the top, as it is. The media
   filesystem must support hard links.
4. Add these lines under `environment`.

   ```yaml
   AUTOMATION_SUBTITLES: "1"
   AUTOMATION_SUBGEN_URL: http://subgen:9000
   # Start only when this much memory is free, in GiB
   AUTOMATION_SUBTITLE_RAM_SLEEPING_GIB: "4"
   ```

   Set the memory limit a little above what your Whisper model needs. The default of
   15 GiB leaves room for a language model on the same host. With less free memory than
   the limit, videos wait in the queue. If Subgen uses a graphics card, a low limit is
   enough.
5. Set `AUTOMATION_APPLY=1` in `.env` and run `docker compose up -d`.
6. Import a new video with speech, and check its subtitle in Stash before you turn on
   backfill or cleanup.

## Queue and backfill

The worker processes one job at a time. Ready jobs are ordered by Stash file
import time, newest first. Existing-library backfill is off by default. When
enabled, it has a configurable minimum interval between inference submissions.
Ready new imports can run during that interval after the active job finishes.
Queue state and retries persist in SQLite.
New skips record a reason such as an existing caption, missing audio, or
no usable subtitle cues. Older skips may have no recorded reason.

Before it contacts Subgen, the sidecar measures speech with a small detector on
the CPU. Whisper names a language and can invent text even for noise, so a video
whose longest unbroken stretch of speech is under
`AUTOMATION_SUBTITLE_MIN_SPEECH_SECONDS` is skipped with the reason
`little_speech`. The default of half a second is deliberately low, to avoid
skipping quiet dialogue. Set it to `0` to turn the check off. The detector is
installed only on x86_64. On other platforms the check is off, and the log says
so. See [Measure speech](operations.md#measure-speech) to try it on finished
videos.

The sidecar detects the spoken language from a 30-second sample. It accepts
English straight away. It confirms any other language with up to five more
samples from other parts of the video, and uses the first language heard twice.

Whisper often reports Norwegian Nynorsk (`nn`) for noise or silence. Languages
in `AUTOMATION_SUBTITLE_NOISE_LANGUAGES` are ignored when another language is
heard. If no two samples agree, the first language outside that list is used,
or the first result if there is none. Set the option to an empty value if your
library contains Nynorsk speech.

Before submitting work, the sidecar checks host `MemAvailable` and memory PSI
`full avg60`. When llama.cpp's private `GET /props` route confirms a loaded
model, the lower memory threshold applies. An unknown model state uses the
sleeping-model threshold, and so does a setup without llama.cpp. If the kernel does not
report memory pressure, only available memory is checked, and the log says so.

## Extract embedded captions

Set `AUTOMATION_SUBTITLE_EXTRACT_EMBEDDED=1` to enable extraction and the
preferred-language policy. For example, add these values to the Compose
service environment.

```yaml
AUTOMATION_SUBTITLE_EXTRACT_EMBEDDED: "1"
AUTOMATION_SUBTITLE_PREFERRED_LANGUAGES: "en,fr"
AUTOMATION_SUBTITLE_LANGUAGE_MATCH: "all"
AUTOMATION_SUBTITLE_EXTRACT_NON_PREFERRED: "0"
AUTOMATION_SUBTITLE_ACCEPT_NON_PREFERRED: "0"
AUTOMATION_SUBTITLE_ENGLISH_AUDIO_FALLBACK: "1"
```

By default, English is preferred and `any` requires one preferred language.
With `all`, every listed language is required. Existing nonempty SRT and VTT
files count for their named language. `AUTOMATION_SUBTITLE_ACCEPT_NON_PREFERRED=1`
allows other and unlabelled captions to satisfy `any`. It has no effect on `all`.

The worker exports supported embedded text as external SRT files without
calling Subgen. Missing or unsupported language tags can be exported unlabelled
when `AUTOMATION_SUBTITLE_EXTRACT_NON_PREFERRED=1`. That setting also exports
eligible tracks outside the preference list. The worker preserves existing
files, leaves forced, commentary and bitmap streams embedded, and uses a unique
container-default track to resolve same-language duplicates when available.
If there is no clear choice, it records an ambiguous track.

For missing preferred languages, Subgen can transcribe the detected speech
language or translate the audio into English. With `any`, the worker tries the
preferred languages in order and stops when one is covered. For example, with
`en,fr`, French audio can produce English first. With `all`, it can produce
both English and French from French audio when both captions are missing.

If none of the preferred languages is achievable, the worker can write an
English fallback. It records any preferred languages still missing and keeps
the English file. Set `AUTOMATION_SUBTITLE_ENGLISH_AUDIO_FALLBACK=0` to limit
inference to transcription in a preferred source language. Extracting a track
retains its language. Translation of existing or extracted subtitle files needs
a separate provider outside this workflow.

With extraction off, the existing caption policy and English-only inference
path remain in use. Local development with extraction needs FFmpeg and the
`iso-codes` language data package.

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
| `AUTOMATION_SUBTITLE_NOISE_LANGUAGES` | `nn` | Comma-separated language codes to treat as noise when another language is heard. |
| `AUTOMATION_SUBTITLE_MIN_SPEECH_SECONDS` | `0.5` | Skip videos whose longest unbroken stretch of speech is shorter. `0` turns the check off. |
| `AUTOMATION_SUBTITLE_MAX_DURATION_SECONDS` | `14400` | Maximum video duration for automatic subtitles. |

## Generated subtitle cleanup

`AUTOMATION_SUBTITLE_CLEANUP` defaults to `off`. Once playback is verified, use
`srt` to remove tracked, unedited SRTs after their videos have been missing
for five minutes. Use `srt-and-directory` to also remove each immediate
directory if it is empty and below a watched root. When other entries remain,
the worker keeps the directory and logs why. Cleanup requires a healthy media
mount. Explicit values of `0` and `1` map to `off` and `srt-and-directory`.

## Renamed and moved videos

When a downloader renames or moves a video within a watched root, the worker
keeps track of the SRT it generated. After the change has settled for two
minutes, it follows an SRT that was renamed with the video. If the SRT was left
behind, the worker renames it to match the video. It leaves edited captions,
captions from other sources, and any caption already using the new name in
place. It also leaves the SRT alone when a new file, such as a better version of
the video, has taken the old name.

Several videos can be renamed one after another, for example when episode numbers
shift. If two videos swap names, their SRTs keep their names.

At startup, and when missing media returns, the worker checks that each video with
a generated SRT is still where it was. If one is not, it searches the watched roots
once for a file with the same inode, size, and modification time, so it also finds
videos that were renamed while the sidecar was stopped. It cannot find a video that
was copied to another filesystem or that has several hard links in the watched
roots.
