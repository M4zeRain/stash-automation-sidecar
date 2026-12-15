"""Run the low-priority subtitle queue independently of Stash's dispatcher."""

from contextlib import closing
from dataclasses import dataclass
import logging
import math
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import time

import requests

import subgen_client
import subtitle_files
import subtitle_queue


log = logging.getLogger('stash-automation.subtitles')
POLL_SECONDS = 15
RESOURCE_RECHECK_SECONDS = 60
AMBIGUOUS_TIMEOUT_RETRY_SECONDS = 18_000
MAX_ATTEMPTS = 4


def number(key, default, *, minimum=0):
    value = float(os.getenv(key, str(default)))
    if not math.isfinite(value) or value < minimum:
        raise ValueError(f'{key} must be a finite number of at least {minimum}')
    return value


def configured_cleanup_mode():
    value = os.getenv('AUTOMATION_SUBTITLE_CLEANUP', 'off').strip().lower()
    mode = {'0': 'off', '1': 'srt-and-directory'}.get(value, value)
    if mode not in ('off', 'srt', 'srt-and-directory'):
        raise ValueError('AUTOMATION_SUBTITLE_CLEANUP must be off, srt or srt-and-directory')
    return mode


@dataclass(frozen=True)
class Config:
    url: str
    llama_props: str
    meminfo: Path
    pressure: Path
    sleeping_gib: float
    loaded_gib: float
    full_avg60: float
    asr_timeout: float
    max_duration: float
    backfill_interval: float
    cleanup_mode: str

    @classmethod
    def from_env(cls):
        return cls(
            os.getenv('AUTOMATION_SUBGEN_URL', 'http://subgen:9000'),
            os.getenv('AUTOMATION_SUBTITLE_LLAMA_PROPS_URL', ''),
            Path(os.getenv('AUTOMATION_SUBTITLE_MEMINFO', '/proc/meminfo')),
            Path(os.getenv('AUTOMATION_SUBTITLE_MEM_PRESSURE', '/proc/pressure/memory')),
            number('AUTOMATION_SUBTITLE_RAM_SLEEPING_GIB', 15),
            number('AUTOMATION_SUBTITLE_RAM_LOADED_GIB', 8),
            number('AUTOMATION_SUBTITLE_MAX_MEMORY_PSI', 2),
            number('AUTOMATION_SUBTITLE_ASR_TIMEOUT_SECONDS', 18_060, minimum=1),
            number('AUTOMATION_SUBTITLE_MAX_DURATION_SECONDS', 14_400, minimum=1),
            number('AUTOMATION_SUBTITLE_BACKFILL_INTERVAL_SECONDS', 900),
            configured_cleanup_mode(),
        )


class Deferred(RuntimeError):
    pass


class Worker:
    def __init__(self, db, media, config, admission, subgen, stop, *, stable_seconds, cleanup_grace):
        self.db = db
        self.media = media
        self.config = config
        self.admission = admission
        self.subgen = subgen
        self.stop = stop
        self.stable_seconds = stable_seconds
        self.cleanup_grace = cleanup_grace

    def run_once(self):
        if self.stop.is_set():
            return
        if not self.media.available():
            if self.config.cleanup_mode != 'off':
                with self.db:
                    self.db.execute('UPDATE subtitle_outputs SET missing_since=NULL WHERE missing_since IS NOT NULL')
            return
        self.maintain_outputs()
        now = time.time()
        hold = self.db.execute("SELECT value FROM settings WHERE key='subtitle_subgen_hold_until'").fetchone()
        if hold and float(hold[0]) > now:
            return
        lease = self.config.asr_timeout + subgen_client.DETECT_TIMEOUT + 2 * subgen_client.EXTRACT_TIMEOUT + 120
        job = subtitle_queue.claim(self.db, now=now, lease_seconds=lease,
                                   backfill_interval=self.config.backfill_interval)
        if job is None:
            return
        try:
            skip_reason = self.process(job)
        except (Deferred, subtitle_files.MediaUnavailable, FileNotFoundError) as exc:
            self.defer(job, str(exc))
        except subgen_client.NoSpeech as exc:
            subtitle_queue.settle(self.db, job, now=time.time(), status='skipped',
                                  error=str(exc), skip_reason=exc.reason)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, requests.RequestException) as exc:
            self.retry(job, exc)
        else:
            status = 'skipped' if skip_reason else 'finished'
            subtitle_queue.settle(self.db, job, now=time.time(), status=status, skip_reason=skip_reason)

    def check_admission(self):
        reason = self.admission.deferred()
        if reason:
            raise Deferred(reason)
        if self.stop.is_set():
            raise Deferred('subtitle worker stopping')

    def defer(self, job, reason):
        now = time.time()
        subtitle_queue.settle(self.db, job, now=now, status='pending',
                              retry_at=now + RESOURCE_RECHECK_SECONDS, error=reason, count_attempt=False)

    def retry(self, job, error):
        reason = str(error)[:500]
        if isinstance(error, subprocess.CalledProcessError):
            reason = f'{Path(error.cmd[0]).name} exited with status {error.returncode}'
        now = time.time()
        delay = min(3600, 60 * 2 ** (job.attempts - 1))
        if isinstance(error, subgen_client.SubgenTimeout):
            delay = max(delay, AMBIGUOUS_TIMEOUT_RETRY_SECONDS)
            with self.db:
                self.db.execute('''
                    INSERT INTO settings(key, value) VALUES ('subtitle_subgen_hold_until', ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value
                ''', (str(now + delay),))
        status = 'failed' if job.attempts >= MAX_ATTEMPTS else 'pending'
        subtitle_queue.settle(self.db, job, now=now, status=status, retry_at=now + delay, error=reason)
        log.warning('Subtitle job %s after attempt %s for file %s: %s', status, job.attempts, job.file_id, reason)

    def process(self, job):
        """Return a skip reason, or None after successful publication."""
        video = Path(job.path)
        with self.media.directory(video.parent) as fd:
            initial = subtitle_files.signature(fd, video.name)
            if initial is None:
                raise Deferred('media file is missing')
            stable, language = subtitle_queue.observe(self.db, job, initial, now=time.time(),
                                                       stable_seconds=self.stable_seconds)
            if not stable:
                raise Deferred('waiting for stable media')
            if subtitle_files.existing_caption(fd, video):
                return 'existing_external_caption'

            with subtitle_files.source_file(fd, video.name, initial) as source:
                metadata = subgen_client.probe_media(source)
                if any(stream.get('codec_type') == 'subtitle' for stream in metadata.get('streams', [])):
                    return 'existing_embedded_caption'
                track_index, duration, offset = subgen_client.select_audio(metadata, self.config.max_duration)
                self.check_admission()
                with TemporaryDirectory(prefix='stash-subtitle-') as scratch:
                    if language is None:
                        sample = Path(scratch) / 'sample.wav'
                        sample_start = max(0, min(duration - 30, duration * (0.1, 0.5, 0)[(job.attempts - 1) % 3]))
                        subgen_client.extract(source, sample, track_index, start=sample_start, duration=30)
                        self.check_source(video, fd, initial)
                        self.check_admission()
                        subtitle_queue.inference_started(self.db, job, time.time())
                        language = self.subgen.detect(sample)
                        subtitle_queue.record_language(self.db, job, language)
                    audio = Path(scratch) / 'audio.flac'
                    subgen_client.extract(source, audio, track_index, duration=min(duration + 1, self.config.max_duration),
                                          max_bytes=int(self.config.max_duration * 32_000) + 1_048_576)
                    self.check_source(video, fd, initial)
                    if subtitle_files.existing_caption(fd, video):
                        return 'caption_already_exists'
                    self.check_admission()
                    subtitle_queue.inference_started(self.db, job, time.time())
                    payload = subgen_client.normalize_srt(self.subgen.english(audio, language), offset)
            if self.stop.is_set():
                raise Deferred('subtitle worker stopping')
            self.check_source(video, fd, initial)
            output = subtitle_files.stage(self.db, self.media, fd, video, initial, payload)
            if output is None:
                self.check_source(video, fd, initial)
                return 'caption_already_exists'
        if not subtitle_files.publish(self.db, self.media, output):
            with self.media.directory(video.parent) as fd:
                self.check_source(video, fd, initial)
            return 'caption_already_exists'
        return None

    def check_source(self, video, fd, initial):
        self.media.check_directory(video.parent, fd)
        if subtitle_files.signature(fd, video.name) != initial:
            raise Deferred('media changed during subtitle generation')

    def maintain_outputs(self):
        rows = self.db.execute(f'''
            SELECT {subtitle_files.OUTPUT_FIELDS} FROM subtitle_outputs WHERE published=0 LIMIT 20
        ''').fetchall()
        for row in rows:
            output = subtitle_files.Output(*row)
            try:
                subtitle_files.publish(self.db, self.media, output)
            except FileNotFoundError:
                if self.media.available():
                    with self.db:
                        self.db.execute('DELETE FROM subtitle_outputs WHERE caption_path=? AND published=0',
                                        (output.caption_path,))
            except OSError as exc:
                log.warning('Could not recover staged subtitle: %s', exc)
        if self.config.cleanup_mode == 'off':
            return
        now = time.time()
        rows = self.db.execute(f'''
            SELECT {subtitle_files.OUTPUT_FIELDS}, missing_since FROM subtitle_outputs
            WHERE published=1 AND checked_at <= ? ORDER BY checked_at, caption_path LIMIT 100
        ''', (now - RESOURCE_RECHECK_SECONDS,)).fetchall()
        for *fields, missing_since in rows:
            output = subtitle_files.Output(*fields)
            try:
                subtitle_files.cleanup(
                    self.db, self.media, output, missing_since, now=now, grace=self.cleanup_grace,
                    remove_empty_directory=self.config.cleanup_mode == 'srt-and-directory',
                )
            except OSError as exc:
                with self.db:
                    self.db.execute('UPDATE subtitle_outputs SET checked_at=?, missing_since=NULL WHERE caption_path=?',
                                    (now, output.caption_path))
                log.warning('Generated subtitle cleanup deferred: %s', exc)


def run(db_path, media, config, stop, *, stable_seconds, cleanup_grace):
    with closing(sqlite3.connect(db_path, timeout=30)) as db, requests.Session() as http:
        log.info('Generated subtitle cleanup mode=%s', config.cleanup_mode)
        if config.cleanup_mode == 'off':
            with db:
                db.execute('UPDATE subtitle_outputs SET missing_since=NULL WHERE missing_since IS NOT NULL')
        http.trust_env = False
        admission = subgen_client.Admission(http, config.meminfo, config.pressure, config.llama_props,
                                            config.sleeping_gib, config.loaded_gib, config.full_avg60)
        subgen = subgen_client.Subgen(http, config.url, config.asr_timeout)
        worker = Worker(db, media, config, admission, subgen, stop,
                        stable_seconds=stable_seconds, cleanup_grace=cleanup_grace)
        while not stop.wait(POLL_SECONDS):
            try:
                worker.run_once()
            except Exception:
                log.exception('Subtitle worker iteration failed')
