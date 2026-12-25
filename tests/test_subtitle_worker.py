from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import os
import shutil
import socket
import subprocess
import time
import unittest
from unittest.mock import MagicMock, Mock, patch
import wave

import requests

import automation
import directory_cleanup
import directory_reports
import subgen_client
import subtitle_files
import subtitle_queue
import subtitle_requeue
import subtitle_speech
from subtitle_tracks import CaptionPolicy, embedded_tracks
import subtitle_worker


SRT = b'1\n00:00:00,100 --> 00:00:01,000\nA test caption.\n'


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.temp / 'media'
        self.root.mkdir()
        self.folder = self.root / 'import'
        self.folder.mkdir()
        self.sentinel = self.root / '.ready'
        self.sentinel.touch()
        self.video = self.folder / 'example.mkv'
        self.caption = self.folder / 'example.en.srt'
        self.enterContext(patch.multiple(
            automation, DB_PATH=self.temp / 'state.db', ROOTS=(self.root,), MEDIA_SENTINEL=self.sentinel,
            SUBTITLES_ENABLED=True, APPLY=True,
        ))
        self.db = self.enterContext(closing(automation.database()))
        self.media = subtitle_files.Media((self.root,), self.sentinel)
        self.config = subtitle_worker.Config('http://subgen.test', '', self.temp / 'meminfo', self.temp / 'pressure',
                                              15, 8, 2, 30, 600, 0, 'off')
        self.admission = Mock()
        self.admission.deferred.return_value = None
        self.subgen = Mock()
        self.subgen.detect.return_value = 'en'
        self.subgen.english.return_value = SRT
        self.worker = subtitle_worker.Worker(self.db, self.media, self.config, self.admission, self.subgen, Event(),
                                             stable_seconds=0, cleanup_grace=300)

    def discover(self, *videos):
        files = [{'id': str(index), 'path': str(path), 'created_at': '2000-01-10T00:00:00Z',
                  'mod_time': '2000-01-10T00:00:00Z', 'size': path.stat().st_size}
                 for index, path in enumerate(videos or (self.video,), 1)]
        subtitle_queue.discover(self.db, [{'files': files}], (self.root,), now=time.time(), backfill=True)

    def stage(self):
        self.video.write_bytes(b'fixture video')
        with self.media.directory(self.folder) as fd:
            return subtitle_files.stage(self.db, self.media, fd, self.video,
                                        subtitle_files.signature(fd, self.video.name), SRT)

    def published(self):
        output = self.stage()
        self.assertTrue(subtitle_files.publish(self.db, self.media, output))
        self.assertEqual(self.caption.read_bytes(), SRT)
        return subtitle_files.Output(*self.db.execute(
            f'SELECT {subtitle_files.OUTPUT_FIELDS} FROM subtitle_outputs',
        ).fetchone())

    def job(self):
        return self.db.execute('SELECT status, attempts, language FROM subtitle_jobs WHERE file_id=?', ('1',)).fetchone()

    def skip_reason(self):
        return self.db.execute('SELECT skip_reason FROM subtitle_jobs WHERE file_id=?', ('1',)).fetchone()[0]

    def synthetic_video(self, *, embedded=False, audio=True):
        if not (shutil.which('ffmpeg') and shutil.which('ffprobe')):
            self.skipTest('the development environment does not have FFmpeg')
        command = ['ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', 'color=size=32x32:duration=2']
        if audio:
            command.extend(('-f', 'lavfi', '-i', 'sine=frequency=880:duration=2'))
        if embedded:
            source = self.temp / 'embedded.srt'
            source.write_bytes(SRT)
            command.extend(('-i', str(source), '-map', '0:v', '-map', '1:a', '-map', '2:s', '-c:s', 'srt'))
        command.extend(('-c:v', 'mpeg4', '-c:a', 'aac', str(self.video)))
        subprocess.run(command, check=True, capture_output=True, timeout=15)
        self.discover()

    def embedded_video(self, *languages, video_start=0, caption_offset=0, audio=False):
        if not (shutil.which('ffmpeg') and shutil.which('ffprobe')):
            self.skipTest('the development environment does not have FFmpeg')
        command = ['ffmpeg', '-v', 'error', '-nostdin', '-copyts', '-itsoffset', str(video_start),
                   '-f', 'lavfi', '-i', 'color=size=32x32:duration=2']
        if audio:
            command.extend(('-itsoffset', str(video_start), '-f', 'lavfi', '-i', 'sine=frequency=880:duration=2'))
        for index, code in enumerate(languages):
            track = self.temp / f'{index}.srt'
            track.write_bytes(SRT.replace(b'A test caption.', f'Synthetic track {index}.'.encode()))
            command.extend(('-itsoffset', str(video_start + caption_offset), '-i', str(track)))
        command.extend(('-map', '0:v', '-c:v', 'mpeg4', '-c:s', 'srt', '-avoid_negative_ts', 'disabled'))
        if audio:
            command.extend(('-map', '1:a', '-c:a', 'aac'))
        for index, code in enumerate(languages):
            command.extend(('-map', f'{index + 1 + audio}:s', f'-metadata:s:s:{index}', f'language={code}',
                            f'-disposition:s:{index}', '0'))
        subprocess.run([*command, str(self.video)], check=True, capture_output=True, timeout=15)
        self.discover()

    def use_caption_policy(self, **options):
        self.worker.config = replace(self.config, caption_policy=CaptionPolicy(**options))

    def little_speech(self, longest):
        self.worker.config = replace(self.worker.config, min_speech_seconds=0.5)
        return patch.object(subtitle_speech, 'measure', **longest)

    def test_little_speech_is_skipped_before_subgen(self):
        self.synthetic_video()
        with self.little_speech({'return_value': {'longest_seconds': 0.4}}):
            self.worker.run_once()
        self.assertEqual(self.job()[0], 'skipped')
        self.assertEqual(self.skip_reason(), 'little_speech')
        self.subgen.detect.assert_not_called()
        self.subgen.english.assert_not_called()
        self.assertFalse(self.caption.exists())

    def test_little_speech_can_be_requeued_after_changing_the_cutoff(self):
        self.synthetic_video()
        with self.little_speech({'return_value': {'longest_seconds': 0.4}}):
            self.worker.run_once()
        self.assertEqual([row[0] for row in subtitle_requeue.candidates(self.db, reason='little_speech')], ['1'])

    def test_enough_speech_is_transcribed(self):
        self.synthetic_video()
        with self.little_speech({'return_value': {'longest_seconds': 0.5}}):
            self.worker.run_once()
        self.assertEqual(self.job()[0], 'finished')
        self.assertTrue(self.caption.exists())

    def test_failed_speech_measurement_is_retried_rather_than_skipped(self):
        self.synthetic_video()
        with self.little_speech({'side_effect': subprocess.CalledProcessError(1, 'ffmpeg')}):
            self.worker.run_once()
        self.assertEqual(self.job()[0], 'pending')
        self.subgen.detect.assert_not_called()

    def test_speech_check_applies_with_a_caption_policy(self):
        self.synthetic_video()
        self.use_caption_policy()
        with self.little_speech({'return_value': {'longest_seconds': 0}}):
            self.worker.run_once()
        self.assertEqual(self.skip_reason(), 'little_speech')

    def test_speech_cutoff_setting(self):
        for setting, expected in ((None, 0.5), ('0', 0), ('1.5', 1.5)):
            environment = {} if setting is None else {'AUTOMATION_SUBTITLE_MIN_SPEECH_SECONDS': setting}
            with patch.dict(os.environ, environment):
                self.assertEqual(subtitle_worker.Config.from_env().min_speech_seconds, expected)

    def test_missing_detector_turns_the_speech_check_off(self):
        config = replace(self.config, min_speech_seconds=0.5)
        with patch.object(subtitle_speech, 'detector'):
            self.assertEqual(subtitle_worker.with_detector(config), config)
        with patch.object(subtitle_speech, 'detector', side_effect=RuntimeError('fixture')):
            with self.assertLogs('stash-automation.subtitles', 'WARNING'):
                self.assertEqual(subtitle_worker.with_detector(config).min_speech_seconds, 0)

    def test_kernel_without_memory_pressure_still_checks_available_memory(self):
        with TemporaryDirectory() as temp:
            meminfo, pressure = Path(temp) / 'meminfo', Path(temp) / 'pressure'
            meminfo.write_text(f'MemAvailable: {8 * 1024 * 1024} kB\n')
            pressure.write_text('full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n')
            config = replace(self.config, meminfo=meminfo, pressure=pressure)
            self.assertEqual(subtitle_worker.with_pressure(config), config)
            pressure.unlink()
            with self.assertLogs('stash-automation.subtitles', 'WARNING'):
                config = subtitle_worker.with_pressure(config)
            self.assertIsNone(subgen_client.Admission(None, meminfo, config.pressure, '', 8, 8, 2).deferred())
            self.assertIn('9 GiB', subgen_client.Admission(None, meminfo, config.pressure, '', 9, 8, 2).deferred())

    def test_worker_extracts_audio_and_publishes_without_altering_video(self):
        self.synthetic_video()
        before = sha256(self.video.read_bytes()).digest()

        def detect(sample):
            self.assertEqual(sample.read_bytes()[:4], b'RIFF')
            return 'fr'

        def english(audio, language):
            self.assertEqual(audio.read_bytes()[:4], b'fLaC')
            self.assertEqual(language, 'fr')
            return SRT

        self.subgen.detect.side_effect = detect
        self.subgen.english.side_effect = english
        self.worker.run_once()
        self.assertEqual(self.job(), ('finished', 1, 'fr'))
        self.assertEqual(sha256(self.video.read_bytes()).digest(), before)
        self.assertRegex(self.caption.read_text(), 'A test caption')
        self.assertEqual(self.admission.deferred.call_count, 3)
        self.assertEqual(self.db.execute('SELECT published, scan_pending FROM subtitle_outputs').fetchone(), (1, 1))

    def test_worker_publishes_valid_cues_when_subgen_returns_invalid_intervals(self):
        self.synthetic_video()
        self.subgen.english.return_value = b'\n'.join((
            SRT,
            b'2\n00:00:01,000 --> 00:00:01,000\nZero duration.\n',
            b'3\n00:00:01,300 --> 00:00:01,200\nReversed interval.\n',
            b'4\n00:00:01,400 --> 00:00:01,800\nA second valid cue.\n',
        ))
        with self.assertLogs('subgen_client', level='WARNING') as logs:
            self.worker.run_once()
        self.assertEqual(self.job(), ('finished', 1, 'en'))
        self.subgen.english.assert_called_once()
        cues = [block.splitlines() for block in self.caption.read_text().strip().split('\n\n')]
        self.assertEqual([(cue[0], cue[-1]) for cue in cues], [('1', 'A test caption.'), ('2', 'A second valid cue.')])
        self.assertIn('Discarded 2 Subgen subtitle cue(s) with non-positive duration', '\n'.join(logs.output))

    def test_forced_or_foreign_external_caption_counts_as_suitable(self):
        self.video.write_bytes(b'fixture video')
        existing = self.folder / 'example.ja.forced.ass'
        existing.write_text('existing subtitle')
        self.discover()
        self.worker.run_once()
        self.assertEqual(self.job()[0], 'skipped')
        self.assertEqual(self.skip_reason(), 'existing_external_caption')
        self.assertEqual(existing.read_text(), 'existing subtitle')
        self.subgen.detect.assert_not_called()
        self.assertFalse(self.caption.exists())

    def test_embedded_caption_counts_as_suitable(self):
        self.synthetic_video(embedded=True)
        self.worker.run_once()
        self.assertEqual(self.job()[0], 'skipped')
        self.assertEqual(self.skip_reason(), 'existing_embedded_caption')
        self.subgen.detect.assert_not_called()
        self.assertFalse(self.caption.exists())

    def test_extracts_preferred_and_optional_languages_without_inference(self):
        self.embedded_video('eng', 'rus')
        self.use_caption_policy(extract_non_preferred=True)
        checksum = sha256(self.video.read_bytes()).digest()
        self.admission.deferred.return_value = 'host memory metrics unavailable'
        self.worker.run_once()
        self.assertEqual(self.job()[0], 'finished')
        self.assertIn(b'Synthetic track 0.', self.caption.read_bytes())
        self.assertIn(b'Synthetic track 1.', self.video.with_suffix('.ru.srt').read_bytes())
        self.assertEqual(sha256(self.video.read_bytes()).digest(), checksum)
        self.assertEqual(self.db.execute('SELECT count(*) FROM subtitle_outputs WHERE published=1').fetchone(), (2,))
        self.admission.deferred.assert_not_called()
        self.subgen.detect.assert_not_called()
        automation.queue_caption_scans(self.db)
        self.assertEqual(self.db.execute("SELECT kind, target FROM tasks").fetchall(),
                         [('caption_scan', str(self.folder))])

    def test_embedded_track_uses_video_timeline_with_delayed_cues(self):
        self.embedded_video('eng', video_start=2, caption_offset=0.5)
        self.use_caption_policy()
        self.worker.run_once()
        self.assertEqual(self.job()[0], 'finished')
        self.assertIn(b'00:00:00,600 --> 00:00:01,500', self.caption.read_bytes())

    def test_any_matching_external_caption_covers_preferred_languages(self):
        self.embedded_video('rus')
        self.use_caption_policy(preferred=('en', 'fr'))
        french = self.video.with_suffix('.fr.vtt')
        french.write_bytes(b'WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nTest\n')
        self.worker.run_once()
        self.assertEqual(self.skip_reason(), 'existing_external_caption')
        self.assertFalse(self.video.with_suffix('.ru.srt').exists())
        self.assertFalse(self.caption.exists())
        self.subgen.detect.assert_not_called()

    def test_all_matching_languages_extracts_only_missing_language(self):
        self.embedded_video('eng', 'fre')
        self.use_caption_policy(preferred=('en', 'fr'), match='all')
        existing = self.video.with_suffix('.eng.vtt')
        existing.write_bytes(b'User English caption')
        self.worker.run_once()
        self.assertEqual(self.job()[0], 'finished')
        self.assertEqual(existing.read_bytes(), b'User English caption')
        self.assertFalse(self.caption.exists())
        self.assertIn(b'Synthetic track 1.', self.video.with_suffix('.fr.srt').read_bytes())
        self.subgen.detect.assert_not_called()

    def test_nonpreferred_external_caption_does_not_prevent_fallback(self):
        self.synthetic_video()
        self.use_caption_policy(preferred=('en', 'fr'))
        french = self.video.with_suffix('.ru.srt')
        french.write_bytes(b'Existing Russian')
        self.subgen.detect.return_value = 'fr'
        self.subgen.english.return_value = SRT
        self.worker.run_once()
        self.assertEqual(self.job()[0], 'finished')
        self.assertEqual(french.read_bytes(), b'Existing Russian')
        self.assertTrue(self.caption.exists())
        self.assertFalse(self.video.with_suffix('.fr.srt').exists())
        self.subgen.english.assert_called_once()
        self.assertEqual(self.subgen.english.call_args.args[1], 'fr')
        self.subgen.transcribe.assert_not_called()

    def test_all_combines_embedded_and_transcribed_languages(self):
        self.embedded_video('eng', audio=True)
        self.use_caption_policy(preferred=('en', 'fr'), match='all')
        self.subgen.detect.return_value = 'fr'
        self.subgen.transcribe.return_value = SRT
        self.worker.run_once()
        self.assertEqual(self.job()[0], 'finished')
        self.assertIn(b'Synthetic track 0.', self.caption.read_bytes())
        self.assertTrue(self.video.with_suffix('.fr.srt').exists())
        self.subgen.transcribe.assert_called_once()
        self.assertEqual(self.subgen.transcribe.call_args.args[1], 'fr')
        self.subgen.english.assert_not_called()

    def test_all_preserves_partial_coverage_and_reports_missing_language(self):
        self.synthetic_video()
        self.use_caption_policy(preferred=('en', 'fr'), match='all', english_audio_fallback=False)
        self.subgen.detect.return_value = 'fr'
        self.subgen.transcribe.return_value = SRT
        self.worker.run_once()
        self.assertEqual(self.skip_reason(), 'preferred_language_unavailable')
        self.assertFalse(self.caption.exists())
        self.assertTrue(self.video.with_suffix('.fr.srt').exists())
        self.assertIn('Missing preferred captions: en', self.db.execute('SELECT last_error FROM subtitle_jobs').fetchone()[0])
        self.subgen.transcribe.assert_called_once()
        self.assertEqual(self.subgen.transcribe.call_args.args[1], 'fr')

    def test_any_generates_english_from_nonpreferred_audio(self):
        self.synthetic_video()
        self.use_caption_policy(preferred=('en', 'fr'))
        self.subgen.detect.return_value = 'de'
        self.worker.run_once()
        self.assertEqual(self.job()[0], 'finished')
        self.assertTrue(self.caption.exists())
        self.subgen.english.assert_called_once()
        self.assertEqual(self.subgen.english.call_args.args[1], 'de')
        self.subgen.transcribe.assert_not_called()

    def test_all_can_create_english_and_french_from_french_audio(self):
        self.synthetic_video()
        self.use_caption_policy(preferred=('en', 'fr'), match='all')
        self.subgen.detect.return_value = 'fr'
        self.subgen.transcribe.return_value = SRT
        self.worker.run_once()
        self.assertEqual(self.job()[0], 'finished')
        self.assertTrue(self.caption.exists())
        self.assertTrue(self.video.with_suffix('.fr.srt').exists())
        self.subgen.english.assert_called_once()
        self.subgen.transcribe.assert_called_once()

    def test_english_fallback_does_not_count_as_a_french_caption(self):
        self.synthetic_video()
        self.use_caption_policy(preferred=('fr',))
        self.subgen.detect.return_value = 'de'
        self.worker.run_once()
        self.assertEqual(self.skip_reason(), 'preferred_language_unavailable')
        self.assertTrue(self.caption.exists())
        self.assertFalse(self.video.with_suffix('.fr.srt').exists())
        self.subgen.english.assert_called_once()
        self.subgen.transcribe.assert_not_called()

    def test_any_uses_a_matching_source_language_ranked_before_english(self):
        self.synthetic_video()
        self.use_caption_policy(preferred=('fr', 'en'))
        self.subgen.detect.return_value = 'fr'
        self.subgen.transcribe.return_value = SRT
        self.worker.run_once()
        self.assertEqual(self.job()[0], 'finished')
        self.assertTrue(self.video.with_suffix('.fr.srt').exists())
        self.assertFalse(self.caption.exists())
        self.subgen.english.assert_not_called()

    def test_duplicate_language_tracks_are_not_guessed(self):
        self.embedded_video('eng', 'en')
        self.use_caption_policy()
        self.worker.run_once()
        self.assertEqual(self.skip_reason(), 'ambiguous_embedded_caption')
        self.assertFalse(self.caption.exists())
        self.subgen.detect.assert_not_called()

    def test_unlabelled_track_is_exported_only_as_unknown(self):
        self.embedded_video('und')
        self.use_caption_policy(extract_non_preferred=True, accept_non_preferred=True)
        self.worker.run_once()
        self.assertTrue(self.video.with_suffix('.srt').exists())
        self.assertFalse(self.caption.exists())
        self.subgen.detect.assert_not_called()

    def test_embedded_extraction_respects_an_ambiguous_stem(self):
        self.embedded_video('eng')
        self.use_caption_policy()
        self.video.with_suffix('.other.mkv').touch()
        self.worker.run_once()
        self.assertEqual(self.skip_reason(), 'ambiguous_video_basename')
        self.assertFalse(self.caption.exists())

    def test_recovers_multiple_staged_subtitles_and_keeps_user_replacement(self):
        self.video.write_bytes(b'synthetic media')
        with self.media.directory(self.folder) as fd:
            signature = subtitle_files.signature(fd, self.video.name)
            english = subtitle_files.stage(self.db, self.media, fd, self.video, signature, SRT, language='en')
            french = subtitle_files.stage(self.db, self.media, fd, self.video, signature, SRT, language='fr')
            self.assertIsNone(subtitle_files.stage(self.db, self.media, fd, self.video, signature, SRT, language='fr'))
            subtitle_files.materialize(self.db, fd, english)
        self.assertIsNotNone(french)
        user_caption = self.video.with_suffix('.en.vtt')
        user_caption.write_bytes(b'User caption installed during restart')
        with closing(automation.database()) as restarted:
            self.worker.db = restarted
            self.worker.maintain_outputs()
        self.assertEqual(user_caption.read_bytes(), b'User caption installed during restart')
        self.assertFalse(self.caption.exists())
        self.assertEqual(self.video.with_suffix('.fr.srt').read_bytes(), SRT)
        self.assertEqual(list(self.folder.glob('.stash-subtitle-*')), [])

    def test_worker_replays_staged_output_before_refunding_previous_owner(self):
        self.video.write_bytes(b'fixture video')
        self.discover()
        with subtitle_queue.worker_slot(automation.DB_PATH) as previous:
            subtitle_queue.claim(self.db, now=time.time(), lease_seconds=300, owner=previous)
            with self.media.directory(self.folder) as fd:
                signature = subtitle_files.signature(fd, self.video.name)
                self.assertIsNotNone(subtitle_files.stage(self.db, self.media, fd, self.video, signature, SRT))
        subtitle_queue.set_pause(self.db, 'all')
        with subtitle_queue.worker_slot(automation.DB_PATH) as current:
            self.assertEqual(subtitle_queue.recover_abandoned(self.db, current), 0)
            self.worker.owner = current
            self.worker.run_once()
            self.assertEqual(self.job()[:2], ('pending', 0))
            self.assertEqual(self.caption.read_bytes(), SRT)
            subtitle_queue.set_pause(self.db, 'none')
            self.worker.run_once()
        self.assertEqual(self.job()[:2], ('finished', 1))
        self.subgen.detect.assert_not_called()
        self.subgen.english.assert_not_called()

    def test_multiple_outputs_cleanup_preserves_edited_caption(self):
        self.embedded_video('eng', 'fre')
        self.use_caption_policy(preferred=('en', 'fr'), match='all')
        self.worker.config = replace(self.worker.config, cleanup_mode='srt-and-directory')
        self.worker.run_once()
        french = self.video.with_suffix('.fr.srt')
        french.write_bytes(b'User edit')
        self.video.unlink()
        with patch.object(subtitle_worker, 'time') as clock:
            clock.time.side_effect = [1000, 1300]
            self.worker.maintain_outputs()
            self.worker.maintain_outputs()
        self.assertFalse(self.caption.exists())
        self.assertEqual(french.read_bytes(), b'User edit')
        self.assertEqual(list(self.folder.iterdir()), [french])

    def test_conversion_failure_retries_without_replacing_completed_language(self):
        self.embedded_video('eng', 'fre')
        self.use_caption_policy(preferred=('en', 'fr'), match='all')
        with patch.object(subgen_client, 'extract_subtitles', side_effect=[
            SRT, subprocess.CalledProcessError(1, ['ffmpeg']),
        ]):
            self.worker.run_once()
        self.assertEqual(self.job()[0], 'pending')
        english = self.caption.stat()
        with self.db:
            self.db.execute('UPDATE subtitle_jobs SET retry_at=0')
        extract = subgen_client.extract_subtitles
        with patch.object(subgen_client, 'extract_subtitles', wraps=extract) as convert:
            self.worker.run_once()
        self.assertEqual(self.job()[0], 'finished')
        convert.assert_called_once()
        self.assertEqual(self.caption.stat().st_ino, english.st_ino)
        self.assertEqual(self.caption.stat().st_mtime_ns, english.st_mtime_ns)

    def test_staged_captions_cannot_publish_after_media_changes(self):
        self.video.write_bytes(b'original media')
        with self.media.directory(self.folder) as fd:
            signature = subtitle_files.signature(fd, self.video.name)
            for language in ('en', 'fr'):
                subtitle_files.stage(self.db, self.media, fd, self.video, signature, SRT, language=language)
        self.video.write_bytes(b'replacement media')
        self.worker.maintain_outputs()
        self.assertEqual(list(self.folder.iterdir()), [self.video])
        self.assertEqual(self.db.execute('SELECT count(*) FROM subtitle_outputs').fetchone(), (0,))

    def test_caption_language_migration_preserves_legacy_records(self):
        self.published()
        with self.db:
            self.db.execute('ALTER TABLE subtitle_outputs DROP COLUMN caption_language')
        with closing(automation.database()) as upgraded:
            row = upgraded.execute('SELECT caption_path, published, caption_language FROM subtitle_outputs').fetchone()
        self.assertEqual(row, (str(self.caption), 1, None))
        self.assertEqual(self.caption.read_bytes(), SRT)

    def test_video_without_audio_records_skip_reason(self):
        self.synthetic_video(audio=False)
        self.worker.run_once()
        self.assertEqual(self.job()[0], 'skipped')
        self.assertEqual(self.skip_reason(), 'no_audio')
        self.subgen.detect.assert_not_called()

    def test_empty_subgen_response_records_skip_reason(self):
        self.synthetic_video()
        self.subgen.english.return_value = b''
        self.worker.run_once()
        self.assertEqual(self.job()[0], 'skipped')
        self.assertEqual(self.skip_reason(), 'no_usable_subtitle_cues')
        self.assertFalse(self.caption.exists())

    def test_caption_added_during_inference_records_collision(self):
        self.synthetic_video()

        def english(audio, language):
            self.caption.write_bytes(b'User caption')
            return SRT

        self.subgen.english.side_effect = english
        self.worker.run_once()
        self.assertEqual(self.job()[0], 'skipped')
        self.assertEqual(self.skip_reason(), 'caption_already_exists')
        self.assertEqual(self.caption.read_bytes(), b'User caption')

    def test_delayed_audio_is_extracted_without_padding_and_caption_offset_is_restored(self):
        if not (shutil.which('ffmpeg') and shutil.which('ffprobe')):
            self.skipTest('the development environment does not have FFmpeg')
        subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', 'color=size=32x32:duration=2',
                        '-itsoffset', '0.75', '-f', 'lavfi', '-i', 'sine=frequency=880:duration=1',
                        '-c:v', 'mpeg4', '-c:a', 'pcm_s16le', str(self.video)],
                       check=True, capture_output=True, timeout=15)
        with self.video.open('rb') as source:
            metadata = subgen_client.probe_media(source.fileno())
            track, duration, offset = subgen_client.select_audio(metadata, 60)
            audio = self.temp / 'extracted.wav'
            subgen_client.extract(source.fileno(), audio, track, duration=duration + 1)
        with wave.open(str(audio)) as stream:
            self.assertAlmostEqual(stream.getnframes() / stream.getframerate(), 1, places=2)
        self.assertAlmostEqual(offset, 0.75, places=2)
        self.assertIn(b'00:00:00,850 --> 00:00:01,750', subgen_client.normalize_srt(SRT, offset))

    def test_resource_deferral_preserves_language_and_attempt_budget(self):
        self.synthetic_video()
        self.admission.deferred.side_effect = [None, None, 'test resource pressure']
        self.worker.run_once()
        self.assertEqual(self.job(), ('pending', 0, 'en'))
        self.subgen.english.assert_not_called()
        self.db.execute('UPDATE subtitle_jobs SET retry_at=0')
        self.db.commit()
        self.admission.deferred.side_effect = None
        self.worker.run_once()
        self.assertEqual(self.job(), ('finished', 1, 'en'))
        self.subgen.detect.assert_called_once()

    def long_video(self):
        if not (shutil.which('ffmpeg') and shutil.which('ffprobe')):
            self.skipTest('the development environment does not have FFmpeg')
        subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', 'color=size=32x32:rate=1:duration=300',
                        '-f', 'lavfi', '-i', 'sine=frequency=880:sample_rate=16000:duration=300',
                        '-c:v', 'mpeg4', '-threads', '1', '-c:a', 'pcm_s16le', str(self.video)], check=True, capture_output=True, timeout=30)
        self.discover()

    def test_language_other_than_english_needs_a_second_matching_sample(self):
        self.long_video()
        for heard, expected in (
            (['en'], 'en'),
            (['es', 'es'], 'es'),
            (['nn', 'en', 'en'], 'en'),
            (['nn', 'nn', 'nn', 'es', 'nn', 'es'], 'es'),
            (['nn', 'nn', 'en', 'nn', 'nn', 'nn'], 'en'),
            (['nn', 'nn', 'nn', 'nn', 'nn', 'nn'], 'nn'),
            (['es', 'fr', 'de', 'it', 'pt', 'ru'], 'es'),
            (['nn', subgen_client.SubgenError('und'), 'en', 'en'], 'en'),
        ):
            with self.subTest(heard=heard):
                self.caption.unlink(missing_ok=True)
                self.db.executescript('DELETE FROM subtitle_jobs; DELETE FROM subtitle_outputs;')
                self.discover()
                self.subgen.detect.reset_mock()
                self.subgen.detect.side_effect = heard
                self.worker.run_once()
                self.assertEqual(self.job(), ('finished', 1, expected))
                self.assertEqual(self.subgen.english.call_args.args[1], expected)
                self.assertEqual(self.subgen.detect.call_count, len(heard))

    def test_language_samples_come_from_separate_parts_of_the_video(self):
        self.long_video()
        self.subgen.detect.side_effect = ['nn'] * 6
        with patch.object(subgen_client, 'extract', wraps=subgen_client.extract) as extract:
            self.worker.run_once()
        starts = [call.kwargs['start'] for call in extract.call_args_list if 'start' in call.kwargs]
        self.assertEqual(len(starts), 6)
        self.assertTrue(all(abs(a - b) >= 30 for i, a in enumerate(starts) for b in starts[:i]))

    def test_noise_languages_can_be_turned_off_or_changed(self):
        for setting, expected in ((None, {'nn'}), ('', set()), (' NN, haw ', {'nn', 'haw'})):
            environment = {} if setting is None else {'AUTOMATION_SUBTITLE_NOISE_LANGUAGES': setting}
            with self.subTest(setting=setting), patch.dict(os.environ, environment, clear=True):
                self.assertEqual(subtitle_worker.Config.from_env().noise_languages, expected)
        with patch.dict(os.environ, {'AUTOMATION_SUBTITLE_NOISE_LANGUAGES': 'norwegian'}):
            with self.assertRaisesRegex(ValueError, 'AUTOMATION_SUBTITLE_NOISE_LANGUAGES'):
                subtitle_worker.Config.from_env()
        self.worker.config = replace(self.config, noise_languages=frozenset())
        self.long_video()
        self.subgen.detect.side_effect = ['nn', 'en', 'nn']
        self.worker.run_once()
        self.assertEqual(self.job(), ('finished', 1, 'nn'))

    def test_timeout_while_confirming_language_holds_subgen_requests(self):
        self.long_video()
        self.subgen.detect.side_effect = ['nn', subgen_client.SubgenTimeout('interrupted')]
        self.worker.run_once()
        self.assertEqual(self.job(), ('pending', 1, None))
        self.subgen.english.assert_not_called()

    def test_ambiguous_timeout_defers_every_subgen_request(self):
        self.synthetic_video()
        other = self.folder / 'other.mkv'
        shutil.copyfile(self.video, other)
        self.discover(self.video, other)
        self.subgen.english.side_effect = subgen_client.SubgenTimeout('simulated timeout')
        self.worker.run_once()
        self.worker.run_once()
        self.subgen.detect.assert_called_once()
        self.assertEqual(self.job(), ('pending', 1, 'en'))
        self.assertEqual(self.db.execute('SELECT attempts FROM subtitle_jobs WHERE file_id=?', ('2',)).fetchone(), (0,))

    def test_unreachable_subgen_is_tried_again_soon_without_using_up_attempts(self):
        self.synthetic_video()
        self.subgen.detect.side_effect = subgen_client.SubgenUnreachable('Subgen cannot be reached')
        start = time.time()
        for attempt in range(6):
            with patch.object(subtitle_worker.time, 'time', return_value=start + attempt * 301):
                self.worker.run_once()
                self.worker.run_once()
        self.assertEqual(self.subgen.detect.call_count, 6)
        self.assertEqual(self.job(), ('pending', 0, None))
        self.subgen.detect.side_effect = None
        with patch.object(subtitle_worker.time, 'time', return_value=start + 6 * 301):
            self.worker.run_once()
        self.assertEqual(self.job()[0], 'finished')

    def test_subgen_that_goes_away_while_confirming_language_is_not_ignored(self):
        self.long_video()
        self.subgen.detect.side_effect = ['nn', subgen_client.SubgenUnreachable('Subgen cannot be reached')]
        self.worker.run_once()
        self.assertEqual(self.job(), ('pending', 0, None))
        self.subgen.english.assert_not_called()

    def test_stability_waits_for_a_second_observation(self):
        self.video.write_bytes(b'fixture video')
        self.discover()
        self.worker.stable_seconds = 120
        self.worker.run_once()
        self.assertEqual(self.job(), ('pending', 0, None))
        self.subgen.detect.assert_not_called()

    def test_missing_videos_do_not_take_every_turn(self):
        self.synthetic_video()
        gone = [self.folder / f'gone-{number}.mkv' for number in range(4)]
        gone.append(self.root / 'gone-folder' / 'gone.mkv')
        for path in gone:
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b'fixture video')
        self.discover(self.video, *gone)
        self.db.execute("UPDATE subtitle_jobs SET imported_at=imported_at+1 WHERE file_id != '1'")
        self.db.commit()
        for path in gone:
            path.unlink()
        gone[-1].parent.rmdir()

        start = time.time()
        for turn in range(len(gone) + 1):
            with patch.object(subtitle_worker.time, 'time', return_value=start + 15 * turn):
                self.worker.run_once()
        self.assertEqual(self.job()[0], 'finished')
        self.assertEqual(self.db.execute("SELECT DISTINCT status, attempts FROM subtitle_jobs WHERE file_id != '1'").fetchall(),
                         [('pending', 0)])

    def test_missing_video_is_checked_at_once_after_stash_finds_it(self):
        self.synthetic_video()
        moved = self.folder / 'renamed.mkv'
        self.video.rename(moved)
        self.worker.run_once()
        self.assertEqual(self.job()[0], 'pending')
        self.discover(moved)
        self.worker.run_once()
        self.assertEqual(self.job()[0], 'finished')

    def test_video_replaced_during_inference_does_not_get_old_captions(self):
        self.synthetic_video()

        def replace_video(*_):
            self.video.unlink()
            self.video.write_bytes(b'replacement video')
            return SRT

        self.subgen.english.side_effect = replace_video
        self.worker.run_once()
        self.assertEqual(self.job(), ('pending', 0, 'en'))
        self.assertFalse(self.caption.exists())

    def test_user_caption_added_after_staging_wins(self):
        output = self.stage()
        self.caption.write_bytes(b'created by user')
        self.assertFalse(subtitle_files.publish(self.db, self.media, output))
        self.assertEqual(self.caption.read_bytes(), b'created by user')
        self.assertEqual(self.db.execute('SELECT count(*) FROM subtitle_outputs').fetchone(), (0,))

    def test_recover_after_linking_output_before_recording_publication(self):
        output = self.stage()
        with self.media.directory(self.folder) as fd:
            output = subtitle_files.materialize(self.db, fd, output)
        os.link(self.folder / output.staging_name, self.caption)
        self.worker.maintain_outputs()
        self.assertEqual(self.caption.read_bytes(), SRT)
        self.assertFalse((self.folder / output.staging_name).exists())
        self.assertEqual(self.db.execute('SELECT published, scan_pending FROM subtitle_outputs').fetchone(), (1, 1))

    def test_recover_partial_staging_without_repeating_inference(self):
        output = self.stage()
        (self.folder / output.staging_name).write_bytes(b'partial')
        self.worker.maintain_outputs()
        self.assertEqual(self.caption.read_bytes(), SRT)
        self.assertFalse((self.folder / output.staging_name).exists())
        self.subgen.english.assert_not_called()

    def test_caption_for_another_video_with_longer_stem_is_not_a_match(self):
        self.video.write_bytes(b'fixture video')
        (self.folder / 'example.alternate.mkv').touch()
        (self.folder / 'example.alternate.fr.srt').write_bytes(SRT)
        with self.media.directory(self.folder) as fd:
            self.assertFalse(subtitle_files.existing_caption(fd, self.video))

    def test_cleanup_removes_sole_unedited_caption_and_its_empty_folder_after_grace(self):
        output = self.published()
        self.video.unlink()
        self.assertFalse(subtitle_files.cleanup(self.db, self.media, output, None, now=1000, grace=300))
        self.assertFalse(subtitle_files.cleanup(self.db, self.media, output, 1000, now=1299, grace=300))
        self.assertTrue(subtitle_files.cleanup(
            self.db, self.media, output, 1000, now=1300, grace=300, remove_empty_directory=True,
        ))
        self.assertFalse(self.folder.exists())
        self.assertTrue(self.root.is_dir())

    def test_cleanup_preserves_edited_captions_and_requires_healthy_mount(self):
        output = self.published()
        self.video.unlink()
        self.sentinel.unlink()
        with self.assertRaises(subtitle_files.MediaUnavailable):
            subtitle_files.cleanup(self.db, self.media, output, 1000, now=1500, grace=300)
        self.sentinel.touch()
        self.caption.write_bytes(b'edited by owner')
        self.assertFalse(subtitle_files.cleanup(self.db, self.media, output, 1000, now=1500, grace=300))
        self.assertEqual(self.caption.read_bytes(), b'edited by owner')

    def test_off_mode_leaves_an_eligible_generated_caption_in_place(self):
        self.published()
        self.video.unlink()
        self.db.execute('UPDATE subtitle_outputs SET missing_since=1000')
        self.db.commit()
        self.worker.maintain_outputs()
        self.assertTrue(self.caption.exists())
        self.assertTrue(self.folder.exists())

    def test_worker_applies_srt_and_directory_cleanup_as_separate_options(self):
        for mode, directory_exists in (('srt', True), ('srt-and-directory', False)):
            with self.subTest(mode=mode):
                self.folder = self.root / mode
                self.folder.mkdir()
                self.video = self.folder / 'example.mkv'
                self.caption = self.folder / 'example.en.srt'
                self.published()
                self.video.unlink()
                self.worker.config = replace(self.config, cleanup_mode=mode)
                with patch.object(subtitle_worker, 'time') as clock:
                    clock.time.side_effect = [1000, 1300]
                    self.worker.maintain_outputs()
                    self.assertTrue(self.caption.exists())
                    self.worker.maintain_outputs()
                self.assertFalse(self.caption.exists())
                self.assertEqual(self.folder.exists(), directory_exists)

    def test_srt_only_cleanup_hands_off_unchanged_empty_directory(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                self.folder = self.root / str(changed)
                self.folder.mkdir()
                self.video = self.folder / 'example.mkv'
                self.caption = self.folder / 'example.en.srt'
                self.published()
                self.video.unlink()
                directory_reports.initialize(self.db)
                reports = directory_reports.DirectoryReports(self.media, automation.EXTENSIONS, 0)
                self.worker.config = replace(self.config, cleanup_mode='srt')
                self.worker.on_caption_removed = reports.note_owned_caption_removal
                self.db.execute('UPDATE subtitle_outputs SET missing_since=1000')
                self.db.commit()
                with patch.object(subtitle_worker, 'time') as clock:
                    clock.time.return_value = 1300
                    self.worker.maintain_outputs()
                self.assertFalse(self.caption.exists())
                self.assertTrue(self.folder.is_dir())
                if changed:
                    self.folder.rename(self.root / 'moved-original')
                    self.folder.mkdir()
                # A normal watcher event can arrive before the directory queue settles.
                reports.note(self.folder)
                reports.settle(self.db)
                now = time.time()
                directory_cleanup.clean_due(self.db, self.media, reports.remove_empty, now=now + 5, grace=60)
                self.assertTrue(self.folder.is_dir())
                directory_cleanup.clean_due(self.db, self.media, reports.remove_empty, now=now + 61, grace=60)
                self.assertEqual(self.folder.is_dir(), changed)

    def test_worker_removes_only_tracked_srt_from_shared_directory_and_logs_why(self):
        self.published()
        self.video.unlink()
        siblings = {
            self.folder / 'other.mkv': b'other video',
            self.folder / 'other.en.srt': SRT,
            self.folder / '.hidden': b'hidden marker',
            self.folder / 'nested' / 'other.txt': b'nested file',
        }
        (self.folder / 'nested').mkdir()
        for path, content in siblings.items():
            path.write_bytes(content)
        self.worker.config = replace(self.config, cleanup_mode='srt-and-directory')
        with patch.object(subtitle_worker, 'time') as clock:
            clock.time.side_effect = [1000, 1300]
            self.worker.maintain_outputs()
            self.assertTrue(self.caption.exists())
            with self.assertLogs('subtitle_files', level='INFO') as logs:
                self.worker.maintain_outputs()
        self.assertFalse(self.caption.exists())
        self.assertEqual(self.db.execute('SELECT count(*) FROM subtitle_outputs').fetchone(), (0,))
        for path, content in siblings.items():
            self.assertEqual(path.read_bytes(), content)
        self.assertIn(f'Kept subtitle directory because other entries remain: {self.folder}', '\n'.join(logs.output))

    def test_cleanup_configuration_defaults_off_and_accepts_explicit_modes(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(subtitle_worker.Config.from_env().cleanup_mode, 'off')
        for setting, mode in (('off', 'off'), ('srt', 'srt'), ('srt-and-directory', 'srt-and-directory'),
                              ('0', 'off'), ('1', 'srt-and-directory')):
            with self.subTest(setting=setting), patch.dict(os.environ, {'AUTOMATION_SUBTITLE_CLEANUP': setting}):
                self.assertEqual(subtitle_worker.Config.from_env().cleanup_mode, mode)
        with patch.dict(os.environ, {'AUTOMATION_SUBTITLE_CLEANUP': 'invalid'}):
            with self.assertRaisesRegex(ValueError, 'AUTOMATION_SUBTITLE_CLEANUP'):
                subtitle_worker.Config.from_env()

    def test_cleanup_preserves_a_caption_rewritten_with_identical_text(self):
        output = self.published()
        self.video.unlink()
        self.caption.write_bytes(SRT)
        changed = int(output.mtime) + 1_000_000_000
        os.utime(self.caption, ns=(changed, changed))
        self.assertFalse(subtitle_files.cleanup(self.db, self.media, output, 1000, now=1500, grace=300))
        self.assertEqual(self.caption.read_bytes(), SRT)

    def test_missing_mount_resets_the_cleanup_grace_period(self):
        self.published()
        self.video.unlink()
        self.db.execute('UPDATE subtitle_outputs SET missing_since=1000')
        self.db.commit()
        self.worker.config = replace(self.config, cleanup_mode='srt')
        self.sentinel.unlink()
        self.worker.run_once()
        self.assertEqual(self.db.execute('SELECT missing_since FROM subtitle_outputs').fetchone(), (None,))
        self.sentinel.touch()
        self.worker.run_once()
        self.assertTrue(self.caption.exists())

    def test_caption_scan_is_retried_without_republishing_or_requesting_audio(self):
        self.published()
        automation.queue_caption_scans(self.db)
        with patch.object(automation, 'gql') as gql:
            gql.side_effect = [{'jobQueue': []}, {'metadataScan': 'first-scan'}]
            automation.advance(self.db)
            sent = gql.call_args.args[1]['input']
            self.assertEqual(sent['paths'], [str(self.folder)])
            self.assertFalse(any(value for key, value in sent.items() if key != 'paths'))
            gql.side_effect = [{'jobQueue': []}, {'findJob': {'status': 'FAILED', 'error': 'temporary'}}]
            automation.advance(self.db)
            self.assertEqual(self.db.execute('SELECT kind, status, attempts FROM tasks').fetchone(),
                             ('caption_scan', 'pending', 1))
            self.db.execute('UPDATE tasks SET updated_at=0')
            self.db.commit()
            gql.side_effect = [{'jobQueue': []}, {'metadataScan': 'second-scan'}]
            automation.advance(self.db)
            self.assertEqual(self.db.execute('SELECT job_id, attempts FROM tasks').fetchone(), ('second-scan', 2))
        self.subgen.english.assert_not_called()

    def test_a_caption_scan_queued_during_a_submission_is_not_lost(self):
        """The worker can remove a caption while the main loop submits a scan of its folder."""
        folder = str(self.folder)
        automation.queue(self.db, 'caption_scan', folder)

        def submit(query, *variables):
            if query == automation.JOBS:
                return {'jobQueue': []}
            if query == automation.JOB:
                return {'findJob': {'status': 'FINISHED'}}
            submitted.append(folder)
            if len(submitted) == 1:
                automation.queue(self.db, 'caption_scan', folder)
            return {'metadataScan': str(len(submitted))}

        submitted = []
        with patch.object(automation, 'gql', side_effect=submit):
            for _ in range(4):
                automation.advance(self.db)
        self.assertEqual(len(submitted), 2)
        self.assertEqual(self.db.execute('SELECT status, dirty FROM tasks').fetchall(), [('finished', 0)])


class SubgenClientTests(unittest.TestCase):
    def test_policy_configuration_and_track_eligibility(self):
        with patch.dict(os.environ, {
            'AUTOMATION_SUBTITLE_EXTRACT_EMBEDDED': 'true',
            'AUTOMATION_SUBTITLE_PREFERRED_LANGUAGES': 'eng,fre',
            'AUTOMATION_SUBTITLE_LANGUAGE_MATCH': 'all',
        }, clear=True):
            policy = subtitle_worker.Config.from_env().caption_policy
        self.assertEqual(policy.preferred, ('en', 'fr'))
        self.assertEqual(policy.missing({'en'}), ('fr',))
        bitmap = {'codec_type': 'subtitle', 'codec_name': 'hdmv_pgs_subtitle', 'tags': {'language': 'en'}}
        forced = {'codec_type': 'subtitle', 'codec_name': 'subrip', 'tags': {'language': 'en'},
                  'disposition': {'forced': 1}}
        self.assertEqual(embedded_tracks({'streams': [bitmap, forced]}, policy, set()), ({}, set()))

    def test_uses_host_memory_and_psi_with_a_non_waking_status_request(self):
        with TemporaryDirectory() as temp:
            meminfo = Path(temp) / 'meminfo'
            pressure = Path(temp) / 'pressure'
            http = Mock()
            http.get.return_value.status_code = 200
            http.get.return_value.json.return_value = {'is_sleeping': True}
            source = subgen_client.Admission(http, meminfo, pressure, 'http://llama.test/props', 15, 8, 2)
            meminfo.write_text(f'MemAvailable: {8 * 1024 * 1024} kB\nSwapFree: 0 kB\n')
            pressure.write_text('some avg10=50.00 avg60=90.00 avg300=0.00 total=0\n'
                                'full avg10=9.00 avg60=2.00 avg300=0.00 total=0\n')
            self.assertIn('15 GiB', source.deferred())
            http.get.assert_called_once_with('http://llama.test/props', timeout=(2, 2), allow_redirects=False)
            http.get.return_value.json.return_value = {'is_sleeping': False}
            self.assertIsNone(source.deferred())
            http.get.return_value.json.return_value = {'is_sleeping': 'false'}
            self.assertIn('15 GiB', source.deferred())
            http.get.return_value.json.return_value = {'is_sleeping': False}
            pressure.write_text('full avg10=0.00 avg60=2.01 avg300=0.00 total=0\n')
            self.assertIn('PSI', source.deferred())
            pressure.unlink()
            self.assertIn('unavailable', source.deferred())

    def test_requests_send_streamed_audio_and_select_the_right_whisper_task(self):
        with TemporaryDirectory() as temp:
            audio = Path(temp) / 'audio.flac'
            audio.write_bytes(b'fake audio payload')
            http = Mock()
            client = subgen_client.Subgen(http, 'http://subgen.test', 30)

            def post(url, **options):
                self.assertTrue(url.endswith('/asr'))
                prepared = requests.Request('POST', url, data=options['data'], headers=options['headers']).prepare()
                body = b''.join(prepared.body)
                self.assertEqual(int(prepared.headers['Content-Length']), len(body))
                self.assertIn(b'name="audio_file"', body)
                self.assertIn(b'fake audio payload', body)
                return response(SRT, 'text/plain')

            http.post.side_effect = post
            self.assertEqual(client.english(audio, 'en'), SRT)
            self.assertEqual(http.post.call_args.kwargs['params']['task'], 'transcribe')
            self.assertEqual(client.english(audio, 'fr'), SRT)
            self.assertEqual(http.post.call_args.kwargs['params']['task'], 'translate')
            self.assertEqual(client.transcribe(audio, 'fr'), SRT)
            self.assertEqual(http.post.call_args.kwargs['params'], {'task': 'transcribe', 'language': 'fr', 'output': 'srt'})

    def test_detect_language_and_reject_error_bodies_even_on_http_200(self):
        with TemporaryDirectory() as temp:
            audio = Path(temp) / 'sample.wav'
            audio.write_bytes(b'sample')
            http = Mock()
            client = subgen_client.Subgen(http, 'http://subgen.test/', 30)
            http.post.return_value = response(b'{"language_code":"fr"}', 'application/json')
            self.assertEqual(client.detect(audio), 'fr')
            self.assertEqual(http.post.call_args.args[0], 'http://subgen.test/detect-language')
            http.post.return_value = response(b'{"status":"timeout"}', 'application/json')
            with self.assertRaises(subgen_client.SubgenTimeout):
                client.english(audio, 'fr')

    def test_only_a_request_that_was_never_sent_counts_as_unreachable(self):
        with (TemporaryDirectory() as temp, socket.create_server(('127.0.0.1', 0)) as server,
              requests.Session() as http):
            http.trust_env = False
            audio = Path(temp) / 'sample.wav'
            audio.write_bytes(b'sample')
            client = subgen_client.Subgen(http, f'http://127.0.0.1:{server.getsockname()[1]}', 5)

            def hang_up():
                connection, _ = server.accept()
                connection.recv(64)
                connection.close()

            thread = Thread(target=hang_up)
            thread.start()
            with self.assertRaises(subgen_client.SubgenTimeout) as interrupted:
                client.detect(audio)
            self.assertNotIsInstance(interrupted.exception, subgen_client.SubgenUnreachable)
            thread.join()
            server.close()
            with self.assertRaises(subgen_client.SubgenUnreachable):
                client.detect(audio)
            http.post = Mock(side_effect=requests.ConnectTimeout())
            with self.assertRaises(subgen_client.SubgenUnreachable):
                client.detect(audio)

    def test_srt_validation_and_audio_offset(self):
        self.assertIn(b'00:00:01,350 --> 00:00:02,250', subgen_client.normalize_srt(SRT, 1.25))
        self.assertIn(b'00:00:00,000 --> 00:00:00,750', subgen_client.normalize_srt(SRT, -0.25))
        with self.assertRaises(subgen_client.SubgenError):
            subgen_client.normalize_srt(b'this is not a caption', 0)

    def test_srt_with_only_invalid_intervals_is_rejected(self):
        body = b'1\n00:00:01,000 --> 00:00:01,000\nZero duration.\n'
        with self.assertRaisesRegex(subgen_client.SubgenError, 'no usable cues'):
            subgen_client.normalize_srt(body, 0)


def response(body, content_type):
    reply = MagicMock(status_code=200, headers={'Content-Type': content_type})
    reply.__enter__.return_value = reply
    reply.iter_content.return_value = [body]
    return reply
