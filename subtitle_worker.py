"""Run the low-priority subtitle queue independently of Stash's dispatcher."""

from contextlib import closing
from dataclasses import dataclass, replace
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
import subtitle_language
import subtitle_moves
import subtitle_queue
import subtitle_requests
import subtitle_speech
from subtitle_tracks import CaptionPolicy, embedded_tracks, language_code, switch


log = logging.getLogger('stash-automation.subtitles')
POLL_SECONDS = 15
RESOURCE_RECHECK_SECONDS = 60
# Stash can list missing files for a long time. A new path or changed file in Stash ends this wait early.
MISSING_RECHECK_SECONDS = 600
AMBIGUOUS_TIMEOUT_RETRY_SECONDS = 18_000
# Every try measures the speech in a video first, so do not try each minute.
UNREACHABLE_RECHECK_SECONDS = 300
MAX_ATTEMPTS = 4


def number(key, default, *, minimum=0):
    value = float(os.getenv(key, str(default)))
    if not math.isfinite(value) or value < minimum:
        raise ValueError(f'{key} must be a finite number of at least {minimum}')
    return value


def configured_backfill_interval():
    return number('AUTOMATION_SUBTITLE_BACKFILL_INTERVAL_SECONDS', 900)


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
    pressure: Path | None
    sleeping_gib: float
    loaded_gib: float
    full_avg60: float
    asr_timeout: float
    max_duration: float
    backfill_interval: float
    cleanup_mode: str
    caption_policy: CaptionPolicy | None = None
    noise_languages: frozenset = frozenset({'nn'})
    min_speech_seconds: float = 0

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
            configured_backfill_interval(),
            configured_cleanup_mode(),
            CaptionPolicy.from_env() if switch('AUTOMATION_SUBTITLE_EXTRACT_EMBEDDED') else None,
            subtitle_language.noise_languages(),
            number('AUTOMATION_SUBTITLE_MIN_SPEECH_SECONDS', 0.5),
        )


def with_detector(config):
    """Turn the speech check off when its detector cannot be loaded."""
    if config.min_speech_seconds:
        try:
            subtitle_speech.detector()
        except RuntimeError as exc:
            log.warning('Videos will not be checked for speech: %s', exc)
            return replace(config, min_speech_seconds=0)
    return config


def with_pressure(config):
    """Rely on available memory alone when the kernel does not report memory pressure."""
    try:
        config.pressure.read_text()
    except OSError as exc:
        log.warning('Memory pressure will not be checked before transcription: %s', exc)
        return replace(config, pressure=None)
    return config


class Deferred(RuntimeError):
    pass


class MissingMedia(Deferred):
    pass


class Worker:
    def __init__(self, db, media, config, admission, subgen, stop, *, stable_seconds, cleanup_grace,
                 owner=None, on_caption_removed=None, moves=None):
        self.db = db
        self.media = media
        self.config = config
        self.admission = admission
        self.subgen = subgen
        self.stop = stop
        self.stable_seconds = stable_seconds
        self.cleanup_grace = cleanup_grace
        self.on_caption_removed = on_caption_removed
        self.owner = owner
        self.moves = moves
        self.watched = False

    def run_once(self):
        if self.stop.is_set():
            return
        if not self.media.available():
            self.watched = False
            if self.config.cleanup_mode != 'off':
                with self.db:
                    self.db.execute('UPDATE subtitle_outputs SET missing_since=NULL WHERE missing_since IS NOT NULL')
            return
        self.recover_moves()
        self.follow_moves()
        self.maintain_outputs()
        if self.owner is not None:
            recovered = subtitle_queue.recover_abandoned(self.db, self.owner)
            if recovered:
                log.info('Recovered %d abandoned subtitle claims', recovered)
        now = time.time()
        if subtitle_requests.run(self.db, self.media, self.config.caption_policy, now=now, moves=self.moves):
            self.publish_staged()
        hold = self.db.execute("SELECT value FROM settings WHERE key='subtitle_subgen_hold_until'").fetchone()
        if self.config.caption_policy is None and hold and float(hold[0]) > now:
            return
        lease = self.config.asr_timeout + subgen_client.DETECT_TIMEOUT + 2 * subgen_client.EXTRACT_TIMEOUT + 120
        job = subtitle_queue.claim(self.db, now=now, lease_seconds=lease,
                                   backfill_interval=self.config.backfill_interval, owner=self.owner)
        if job is None:
            return
        try:
            skip_reason = self.process(job)
        except (MissingMedia, FileNotFoundError) as exc:
            self.defer(job, str(exc), MISSING_RECHECK_SECONDS)
        except (Deferred, subtitle_files.MediaUnavailable) as exc:
            self.defer(job, str(exc), RESOURCE_RECHECK_SECONDS)
        except subgen_client.SubgenUnreachable as exc:
            with self.db:
                subtitle_queue.hold_inference(self.db, time.time() + UNREACHABLE_RECHECK_SECONDS)
            self.defer(job, str(exc), UNREACHABLE_RECHECK_SECONDS)
            log.warning('Subgen cannot be reached; trying again in %d minutes', UNREACHABLE_RECHECK_SECONDS // 60)
        except subgen_client.SubtitleSkipped as exc:
            subtitle_queue.settle(self.db, job, now=time.time(), status='skipped',
                                  error=str(exc), skip_reason=exc.reason)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, requests.RequestException) as exc:
            self.retry(job, exc)
        else:
            status = 'skipped' if skip_reason else 'finished'
            subtitle_queue.settle(self.db, job, now=time.time(), status=status, skip_reason=skip_reason)

    def check_admission(self):
        if self.config.caption_policy is not None:
            hold = self.db.execute("SELECT value FROM settings WHERE key='subtitle_subgen_hold_until'").fetchone()
            if hold and float(hold[0]) > time.time():
                raise Deferred('waiting for an interrupted Subgen request')
        reason = self.admission.deferred()
        if reason:
            raise Deferred(reason)
        if self.stop.is_set():
            raise Deferred('subtitle worker stopping')

    def defer(self, job, reason, delay):
        now = time.time()
        subtitle_queue.settle(self.db, job, now=now, status='pending',
                              retry_at=now + delay, error=reason, count_attempt=False)

    def retry(self, job, error):
        reason = str(error)[:500]
        if isinstance(error, subprocess.CalledProcessError):
            reason = f'{Path(error.cmd[0]).name} exited with status {error.returncode}'
        now = time.time()
        delay = min(3600, 60 * 2 ** (job.attempts - 1))
        if isinstance(error, subgen_client.SubgenTimeout):
            delay = max(delay, AMBIGUOUS_TIMEOUT_RETRY_SECONDS)
            with self.db:
                subtitle_queue.hold_inference(self.db, now + delay)
        status = 'failed' if job.attempts >= MAX_ATTEMPTS else 'pending'
        subtitle_queue.settle(self.db, job, now=now, status=status, retry_at=now + delay, error=reason)
        log.warning('Subtitle job %s after attempt %s for file %s: %s', status, job.attempts, job.file_id, reason)

    def process(self, job):
        """Return a skip reason, or None after successful publication."""
        video = Path(job.path)
        with self.media.directory(video.parent) as fd:
            initial = subtitle_files.signature(fd, video.name)
            if initial is None:
                raise MissingMedia('media file is missing')
            stable, language = subtitle_queue.observe(self.db, job, initial, now=time.time(),
                                                       stable_seconds=self.stable_seconds)
            if not stable:
                raise Deferred('waiting for stable media')
            if self.moves is not None and self.moves.awaits_caption(job.path):
                raise Deferred("waiting for the video's earlier caption")
            policy = self.config.caption_policy
            if policy is None and subtitle_files.existing_caption(fd, video):
                return None if self.has_owned_output(video, fd, initial) else 'existing_external_caption'
            if (policy is not None and not policy.extract_non_preferred
                    and not policy.missing(subtitle_files.present_languages(fd, video))):
                return None if self.has_owned_output(video, fd, initial) else 'existing_external_caption'

            with subtitle_files.source_file(fd, video.name, initial) as source:
                metadata = subgen_client.probe_media(source)
                if policy is not None:
                    return self.process_captions(job, video, fd, initial, source, metadata, language, policy)
                if any(stream.get('codec_type') == 'subtitle' for stream in metadata.get('streams', [])):
                    return 'existing_embedded_caption'
                published = self.infer(job, video, fd, initial, source, metadata, language)
                return None if published else 'caption_already_exists'

    def process_captions(self, job, video, fd, initial, source, metadata, language, policy):
        if subtitle_files.ambiguous_video_stem(fd, video):
            return 'ambiguous_video_basename'
        created = False
        present = subtitle_files.present_languages(fd, video)
        tracks, ambiguous = embedded_tracks(metadata, policy, present)
        if tracks:
            start = subgen_client.video_start(metadata)
            with TemporaryDirectory(prefix='stash-subtitle-') as scratch:
                for index, (code, track) in enumerate(tracks.items()):
                    if self.caption_blocked(video, fd, code):
                        continue
                    self.check_source(video, fd, initial)
                    self.renew(job, subgen_client.EXTRACT_TIMEOUT)
                    try:
                        payload = subgen_client.extract_subtitles(
                            source, Path(scratch) / f'{index}.srt', track.get('index'), video_offset=start,
                        )
                    except subgen_client.SubtitleSkipped:
                        continue
                    created |= self.publish_caption(video, fd, initial, payload, code)

        missing = policy.missing(subtitle_files.present_languages(fd, video))
        eligible = tuple(code for code in missing if code not in ambiguous and not self.caption_blocked(video, fd, code))
        if eligible:
            try:
                created |= self.infer(job, video, fd, initial, source, metadata, language, eligible=eligible)
            except subgen_client.SubtitleSkipped as exc:
                raise subgen_client.SubtitleSkipped(f'{exc}. Missing preferred captions: {", ".join(missing)}',
                                                    reason=exc.reason) from exc
            missing = policy.missing(subtitle_files.present_languages(fd, video))
        if missing:
            reason = 'ambiguous_embedded_caption' if ambiguous.intersection(missing) else 'preferred_language_unavailable'
            raise subgen_client.SubtitleSkipped(f'Missing preferred captions: {", ".join(missing)}', reason=reason)
        if created or self.has_owned_output(video, fd, initial):
            return None
        return 'existing_external_caption'

    def infer(self, job, video, fd, initial, source, metadata, language, *, eligible=None):
        track, duration, offset = subgen_client.select_audio(metadata, self.config.max_duration)
        self.check_admission()
        self.check_speech(job, video, fd, initial, source, track)
        with TemporaryDirectory(prefix='stash-subtitle-') as scratch:
            scratch = Path(scratch)
            if language is None:
                language = self.detect_language(job, video, fd, initial, source, track, duration, scratch)
                subtitle_queue.record_language(self.db, job, language)
            spoken = language_code(language) if eligible is not None else language
            policy = self.config.caption_policy
            targets = (None,) if eligible is None else policy.inference_targets(
                eligible, subtitle_files.present_languages(fd, video), spoken,
            )
            if not targets:
                return False
            audio = scratch / 'audio.flac'
            if eligible is not None:
                self.renew(job, subgen_client.EXTRACT_TIMEOUT)
            subgen_client.extract(source, audio, track, duration=min(duration + 1, self.config.max_duration),
                                  max_bytes=int(self.config.max_duration * 32_000) + 1_048_576)
            created = False
            empty_result = None
            for code in targets:
                self.check_source(video, fd, initial)
                if self.caption_blocked(video, fd, code):
                    continue
                if eligible is not None:
                    if not policy.missing(subtitle_files.present_languages(fd, video)):
                        break
                    self.renew(job, self.config.asr_timeout)
                self.check_admission()
                use_english = code is None or (code == 'en' and spoken != 'en')
                submit = self.subgen.english if use_english else self.subgen.transcribe
                body = self.request_inference(job, submit, audio, language)
                try:
                    payload = subgen_client.normalize_srt(body, offset)
                except subgen_client.SubtitleSkipped as exc:
                    empty_result = exc
                    continue
                created |= self.publish_caption(video, fd, initial, payload, code)
            if not created and empty_result is not None:
                raise empty_result
            return created

    def check_speech(self, job, video, fd, initial, source, track):
        """Skip videos without speech, because Whisper names a language and invents text even for noise."""
        cutoff = self.config.min_speech_seconds
        if not cutoff:
            return
        self.renew(job, subgen_client.EXTRACT_TIMEOUT)
        measured = subtitle_speech.measure(source, track, self.config.max_duration)
        self.check_source(video, fd, initial)
        if subtitle_speech.little(measured, cutoff):
            longest = measured['longest_seconds']
            log.info('Skipped file %s: its longest stretch of speech is %gs', job.file_id, longest)
            raise subgen_client.SubtitleSkipped(f'longest stretch of speech is {longest:g}s', reason='little_speech')

    def detect_language(self, job, video, fd, initial, source, track, duration, scratch):
        """Return the spoken language, confirming anything but English with samples from elsewhere.

        Whisper can report an unrelated language for noise or silence, and Subgen does not return its confidence.
        """
        noise = self.config.noise_languages
        heard = []
        for index, start in enumerate(subtitle_language.sample_starts(duration, job.attempts)):
            sample = scratch / f'sample-{index}.wav'
            self.renew(job, subgen_client.EXTRACT_TIMEOUT + subgen_client.DETECT_TIMEOUT)
            subgen_client.extract(source, sample, track, start=start,
                                  duration=subtitle_language.SAMPLE_SECONDS)
            self.check_source(video, fd, initial)
            self.check_admission()
            try:
                language = self.request_inference(job, self.subgen.detect, sample)
            except subgen_client.SubgenTimeout:
                raise
            except subgen_client.SubgenError:
                if not heard:
                    raise
                continue
            heard.append(language)
            if heard == ['en'] or subtitle_language.agreed(heard, noise):
                break
        language = subtitle_language.choose(heard, noise)
        if len(heard) > 1:
            log.info('Language samples for file %s: %s; using %s', job.file_id, ', '.join(heard), language)
        self.renew(job, subgen_client.EXTRACT_TIMEOUT + self.config.asr_timeout)
        return language

    def request_inference(self, job, submit, *args):
        if not subtitle_queue.inference_started(self.db, job, time.time()):
            raise Deferred('subtitle claim is no longer active')
        try:
            result = submit(*args)
        except requests.RequestException as exc:
            raise subgen_client.SubgenTimeout('Subgen request interrupted') from exc
        subtitle_queue.inference_finished(self.db, job)
        return result

    def caption_blocked(self, video, fd, language):
        return subtitle_files.caption_blocked(fd, video, subtitle_files.caption_path(video, language), language)

    def renew(self, job, timeout):
        if self.stop.is_set():
            raise Deferred('subtitle worker stopping')
        if not subtitle_queue.renew(self.db, job, now=time.time(), lease_seconds=timeout + 120):
            raise Deferred('subtitle claim is no longer active')

    def publish_caption(self, video, fd, initial, payload, language):
        if self.stop.is_set():
            raise Deferred('subtitle worker stopping')
        self.check_source(video, fd, initial)
        output = subtitle_files.stage(self.db, self.media, fd, video, initial, payload, language=language)
        if output is not None and subtitle_files.publish(self.db, self.media, output):
            return True
        self.check_source(video, fd, initial)
        return False

    def has_owned_output(self, video, fd, initial):
        rows = self.db.execute(f'''
            SELECT {subtitle_files.OUTPUT_FIELDS} FROM subtitle_outputs
            WHERE video_path=? AND signature=? AND published=1
        ''', (str(video), initial)).fetchall()
        return any(subtitle_files.owned(fd, Path(row[0]).name, subtitle_files.Output(*row)) for row in rows)

    def check_source(self, video, fd, initial):
        self.media.check_directory(video.parent, fd)
        if subtitle_files.signature(fd, video.name) != initial:
            raise Deferred('media changed during subtitle generation')

    def recover_moves(self):
        """Renames are not reported while the sidecar is stopped or the media is unavailable."""
        if self.moves is not None and not self.watched:
            subtitle_moves.recover(self.db, self.media, self.moves)
            self.watched = self.media.available()

    def follow_moves(self):
        if self.moves is not None:
            subtitle_moves.follow(self.db, self.media, self.moves, on_caption_removed=self.on_caption_removed)

    def publish_staged(self):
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

    def maintain_outputs(self):
        self.publish_staged()
        if self.config.cleanup_mode == 'off':
            return
        remove_directory = self.config.cleanup_mode == 'srt-and-directory'
        on_caption_removed = self.on_caption_removed if not remove_directory else None
        now = time.time()
        rows = self.db.execute(f'''
            SELECT {subtitle_files.OUTPUT_FIELDS}, missing_since FROM subtitle_outputs
            WHERE published=1 AND checked_at <= ? ORDER BY checked_at, caption_path LIMIT 100
        ''', (now - RESOURCE_RECHECK_SECONDS,)).fetchall()
        for *fields, missing_since in rows:
            output = subtitle_files.Output(*fields)
            if self.moves is not None and self.moves.affects(output.video_path):
                continue
            try:
                subtitle_files.cleanup(
                    self.db, self.media, output, missing_since, now=now, grace=self.cleanup_grace,
                    remove_empty_directory=remove_directory, on_caption_removed=on_caption_removed,
                )
            except OSError as exc:
                with self.db:
                    self.db.execute('UPDATE subtitle_outputs SET checked_at=?, missing_since=NULL WHERE caption_path=?',
                                    (now, output.caption_path))
                log.warning('Generated subtitle cleanup deferred: %s', exc)


def run(db_path, media, config, stop, *, stable_seconds, cleanup_grace, on_caption_removed=None, moves=None):
    with (subtitle_queue.worker_slot(db_path) as owner,
          closing(sqlite3.connect(db_path, timeout=30)) as db, requests.Session() as http):
        config = with_pressure(with_detector(config))
        log.info('Generated subtitle cleanup mode=%s minimum_speech=%gs', config.cleanup_mode, config.min_speech_seconds)
        if config.cleanup_mode == 'off':
            with db:
                db.execute('UPDATE subtitle_outputs SET missing_since=NULL WHERE missing_since IS NOT NULL')
        http.trust_env = False
        admission = subgen_client.Admission(http, config.meminfo, config.pressure, config.llama_props,
                                            config.sleeping_gib, config.loaded_gib, config.full_avg60)
        subgen = subgen_client.Subgen(http, config.url, config.asr_timeout)
        worker = Worker(db, media, config, admission, subgen, stop,
                        stable_seconds=stable_seconds, cleanup_grace=cleanup_grace, owner=owner,
                        on_caption_removed=on_caption_removed, moves=moves)
        while not stop.wait(POLL_SECONDS):
            try:
                worker.run_once()
            except Exception:
                log.exception('Subtitle worker iteration failed')
