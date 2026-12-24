"""Choose the spoken language from short samples, and recheck finished subtitle jobs."""

import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time

import subgen_client
import subtitle_files


SAMPLE_SECONDS = 30
MAX_SAMPLES = 6
MEMORY_WAIT_SECONDS = 600


class CheckStopped(RuntimeError):
    """End the whole check rather than skip one video."""


def sample_starts(duration, attempt=1):
    """Choose samples that do not overlap, starting elsewhere on each retry."""
    first = (0.1, 0.5, 0)[(attempt - 1) % 3]
    starts = []
    for fraction in (first, 0.5, 0.8, 0.1, 0.3, 0.65, 0.95):
        start = max(0, min(duration - SAMPLE_SECONDS, duration * fraction))
        if len(starts) < MAX_SAMPLES and all(abs(start - other) >= SAMPLE_SECONDS for other in starts):
            starts.append(start)
    return starts


def noise_languages():
    """Read the languages Whisper tends to report for audio without clear speech."""
    value = os.getenv('AUTOMATION_SUBTITLE_NOISE_LANGUAGES', 'nn')
    codes = frozenset(code.strip().lower() for code in value.split(',') if code.strip())
    if any(not re.fullmatch('[a-z]{2,3}', code) for code in codes):
        raise ValueError('AUTOMATION_SUBTITLE_NOISE_LANGUAGES must be a comma-separated list of language codes')
    return codes


def agreed(heard, noise=frozenset()):
    """Return the first language heard twice, ignoring noise, or None."""
    speech = [code for code in heard if code not in noise]
    return next((code for index, code in enumerate(speech) if code in speech[:index]), None)


def choose(heard, noise=frozenset()):
    """Return English if heard first, else the agreed language, else the first that is not noise."""
    if heard[0] == 'en':
        return 'en'
    return agreed(heard, noise) or next((code for code in heard if code not in noise), heard[0])


def selected_jobs(db, *, language=None, file_ids=(), limit=None):
    query = "SELECT file_id, path, language FROM subtitle_jobs WHERE listed=1 AND status='finished'"
    parameters = []
    if language:
        query += ' AND language=?'
        parameters.append(language)
    if file_ids:
        query += ' AND file_id IN (' + ','.join('?' for _ in file_ids) + ')'
        parameters.extend(file_ids)
    query += ' ORDER BY file_id'
    if limit is not None:
        query += ' LIMIT ?'
        parameters.append(limit)
    return db.execute(query, parameters).fetchall()


def require_idle(db):
    if db.execute("SELECT value FROM settings WHERE key='subtitle_pause'").fetchone() != ('all',):
        raise ValueError('Pause all subtitle work before checking languages')
    if db.execute("SELECT 1 FROM subtitle_jobs WHERE status='running' LIMIT 1").fetchone():
        raise ValueError('Wait for the running subtitle job to finish')
    hold = db.execute("SELECT value FROM settings WHERE key='subtitle_subgen_hold_until'").fetchone()
    if hold and float(hold[0]) > time.time():
        raise ValueError('Waiting for an interrupted Subgen request. Check the subtitle status for the time')


def wait_for_memory(admission):
    started = None
    while reason := admission.deferred():
        now = time.monotonic()
        started = now if started is None else started
        if now - started > MEMORY_WAIT_SECONDS:
            raise CheckStopped(f'Stopped because of {reason}')
        time.sleep(15)


def check_finished(db, media, admission, subgen, max_duration, noise, **selection):
    """Sample finished videos again and report the result without changing jobs or captions."""
    if not media.available():
        raise ValueError('The media sentinel or watched roots are unavailable')
    counts = dict(checked=0, same=0, different=0, unclear=0, errors=0)
    for file_id, path, recorded in selected_jobs(db, **selection):
        require_idle(db)
        counts['checked'] += 1
        record = dict(file_id=file_id, recorded=recorded)
        try:
            samples = sample_video(media, admission, subgen, Path(path), max_duration, noise)
        except subgen_client.SubgenTimeout:
            raise
        except (OSError, ValueError, subgen_client.SubgenError, subprocess.SubprocessError) as exc:
            # File errors can contain the media path.
            record['error'] = str(exc) if isinstance(exc, subgen_client.SubgenError) else type(exc).__name__
            counts['errors'] += 1
            yield record
            continue
        heard = [code for code in samples if code]
        language = agreed(heard, noise)
        record.update(samples=samples, result=choose(heard, noise), agreed=language is not None)
        counts['unclear' if language is None else 'same' if language == recorded else 'different'] += 1
        yield record
    yield dict(summary=counts)


def sample_video(media, admission, subgen, video, max_duration, noise):
    samples = []
    with media.directory(video.parent) as fd:
        initial = subtitle_files.signature(fd, video.name)
        if initial is None:
            raise FileNotFoundError
        with (subtitle_files.source_file(fd, video.name, initial) as source,
              TemporaryDirectory(prefix='stash-language-') as scratch):
            track, duration, _ = subgen_client.select_audio(subgen_client.probe_media(source), max_duration)
            for index, start in enumerate(sample_starts(duration)):
                sample = Path(scratch) / f'sample-{index}.wav'
                subgen_client.extract(source, sample, track, start=start, duration=SAMPLE_SECONDS)
                wait_for_memory(admission)
                try:
                    samples.append(subgen.detect(sample))
                except subgen_client.SubgenTimeout:
                    raise
                except subgen_client.SubgenError:
                    samples.append(None)
                # Take at least three samples so that disagreement is visible.
                if len(samples) >= 3 and agreed([code for code in samples if code], noise):
                    break
    if not any(samples):
        raise subgen_client.SubgenError('Subgen did not identify a spoken language')
    return samples
