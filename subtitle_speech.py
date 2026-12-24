"""Measure how much speech a video contains, without Subgen."""

from pathlib import Path
import resource
import subprocess
from threading import Timer
import time

import subgen_client
import subtitle_files
from subtitle_language import selected_jobs


SAMPLE_RATE = 16_000
SPEECH = 0.5
CONFIDENT = 0.8


def detector():
    try:
        from silero_vad_lite import SileroVAD
        return SileroVAD(SAMPLE_RATE)
    except (ImportError, OSError) as exc:
        raise RuntimeError('The speech detector is only installed on x86_64') from exc


def little(measured, cutoff):
    """Judge by the longest stretch, because total speech depends on the video's length."""
    return measured['longest_seconds'] < cutoff


def measure(source, track, max_duration):
    """Decode one audio track as a stream and return its length and speech in seconds."""
    vad = detector()
    size = vad.window_size_samples
    command = ['ffmpeg', '-v', 'error', '-nostdin', '-threads', '1', '-i', f'/proc/self/fd/{source}',
               '-map', f'0:{track}', '-vn', '-sn', '-dn', '-t', str(max_duration),
               '-ac', '1', '-ar', str(SAMPLE_RATE), '-f', 'f32le', '-']
    windows = speech = confident = run = longest = 0
    with subprocess.Popen(command, pass_fds=(source,), stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        limit = Timer(subgen_client.EXTRACT_TIMEOUT, process.kill)
        limit.start()
        try:
            while chunk := process.stdout.read(size * 4):
                samples = bytearray(chunk.ljust(size * 4, b'\0'))
                score = vad.process(memoryview(samples).cast('f'))
                windows += 1
                speech += score >= SPEECH
                confident += score >= CONFIDENT
                run = run + 1 if score >= SPEECH else 0
                longest = max(longest, run)
            status = process.wait()
        except BaseException:
            process.kill()
            raise
        finally:
            limit.cancel()
    if status:
        raise subprocess.CalledProcessError(status, command[0])
    if not windows:
        raise subgen_client.SubgenError('audio track has no samples')
    seconds = size / SAMPLE_RATE
    return dict(duration_seconds=round(windows * seconds, 1), speech_seconds=round(speech * seconds, 1),
                confident_seconds=round(confident * seconds, 1), longest_seconds=round(longest * seconds, 1))


def measure_video(media, video, max_duration):
    with media.directory(video.parent) as fd:
        initial = subtitle_files.signature(fd, video.name)
        if initial is None:
            raise FileNotFoundError
        with subtitle_files.source_file(fd, video.name, initial) as source:
            track, _, _ = subgen_client.select_audio(subgen_client.probe_media(source), max_duration)
            return measure(source, track, max_duration)


def check_finished(db, media, max_duration, cutoff, **selection):
    if not media.available():
        raise ValueError('The media sentinel or watched roots are unavailable')
    detector()
    started = time.monotonic()
    checked = errors = audio = below = 0
    for file_id, path, language in selected_jobs(db, **selection):
        checked += 1
        record = dict(file_id=file_id, recorded=language)
        try:
            record.update(measure_video(media, Path(path), max_duration))
            audio += record['duration_seconds']
            record['little_speech'] = little(record, cutoff)
            below += record['little_speech']
        except (OSError, ValueError, subgen_client.SubgenError, subprocess.SubprocessError) as exc:
            # File errors can contain the media path.
            record['error'] = str(exc) if isinstance(exc, subgen_client.SubgenError) else type(exc).__name__
            errors += 1
        yield record
    usage = [resource.getrusage(who) for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]
    yield dict(summary=dict(
        checked=checked, errors=errors, little_speech=below, audio_seconds=round(audio),
        elapsed_seconds=round(time.monotonic() - started, 1),
        cpu_seconds=round(sum(use.ru_utime + use.ru_stime for use in usage), 1),
        # Linux reports KiB. The peaks need not coincide, so this is an upper bound for one decoder.
        peak_memory_mib=round(sum(use.ru_maxrss for use in usage) / 1024),
    ))
