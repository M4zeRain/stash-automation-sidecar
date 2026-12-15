from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import os
import shutil
import subprocess
import time
import unittest
from unittest.mock import MagicMock, Mock, patch
import wave

import requests

import automation
import subgen_client
import subtitle_files
import subtitle_queue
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

    def test_stability_waits_for_a_second_observation(self):
        self.video.write_bytes(b'fixture video')
        self.discover()
        self.worker.stable_seconds = 120
        self.worker.run_once()
        self.assertEqual(self.job(), ('pending', 0, None))
        self.subgen.detect.assert_not_called()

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


class SubgenClientTests(unittest.TestCase):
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
