from contextlib import closing, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

import automation
import subgen_client
import subtitle_files
import subtitle_maintenance
import subtitle_speech
import subtitle_worker


WORDS = 'The quick brown fox jumps over the lazy dog. Please call me tomorrow morning about the meeting.'


def has_flite():
    return bool(shutil.which('ffmpeg')) and ' flite ' in subprocess.run(
        ['ffmpeg', '-v', 'error', '-filters'], capture_output=True, text=True, timeout=30).stdout


class SubtitleSpeechTests(unittest.TestCase):
    def setUp(self):
        try:
            subtitle_speech.detector()
        except RuntimeError:
            self.skipTest('the speech detector is not available on this platform')
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.temp / 'media'
        self.root.mkdir()
        self.sentinel = self.root / '.ready'
        self.sentinel.touch()
        self.db_path = self.temp / 'state.db'
        self.enterContext(patch.multiple(automation, DB_PATH=self.db_path, ROOTS=(self.root,),
                                         MEDIA_SENTINEL=self.sentinel, SUBTITLES_ENABLED=True))
        self.db = self.enterContext(closing(automation.database()))

    def add_job(self, file_id, audio=None, *, language='en', status='finished'):
        path = self.root / f'private-fixture-{file_id}.mkv'
        if audio:
            subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', 'color=size=32x32:rate=5:duration=20',
                            '-f', 'lavfi', '-i', audio, '-t', '20', '-c:v', 'mpeg4', '-c:a', 'flac', str(path)], check=True, capture_output=True, timeout=30)
        else:
            path.write_bytes(b'not a video')
        with self.db:
            self.db.execute('''
                INSERT INTO subtitle_jobs(file_id, path, imported_at, modified_at, size, backfill, status, language)
                VALUES (?, ?, 1, 'fixture', 16, 1, ?, ?)
            ''', (file_id, str(path), status, language))
        return path

    def check(self, *args):
        output = StringIO()
        with redirect_stdout(output):
            subtitle_maintenance.main(['check-speech', *args], db_path=self.db_path)
        self.assertNotIn('private-fixture', output.getvalue())
        return [json.loads(line) for line in output.getvalue().splitlines()]

    @unittest.skipUnless(has_flite(), 'FFmpeg cannot synthesize speech here')
    def test_separates_speech_from_noise_without_changing_state(self):
        self.add_job('1', f"flite=text='{WORDS}':voice=slt,adelay=4000,apad")
        self.add_job('2', 'anoisesrc=color=pink:amplitude=0.3:r=48000:seed=1')
        self.add_job('3', 'anullsrc=r=48000:cl=stereo')
        before = list(self.db.iterdump())
        speech, noise, silence, summary = self.check('--all')
        self.assertGreater(speech['speech_seconds'], 2)
        self.assertLess(speech['speech_seconds'], 10)
        self.assertLessEqual(speech['longest_seconds'], speech['speech_seconds'])
        self.assertLessEqual(speech['confident_seconds'], speech['speech_seconds'])
        for row in (noise, silence):
            self.assertEqual((row['speech_seconds'], row['longest_seconds']), (0, 0))
            self.assertAlmostEqual(row['duration_seconds'], 20, delta=0.5)
        self.assertEqual([row['little_speech'] for row in (speech, noise, silence)], [False, True, True])
        self.assertEqual(summary['summary']['little_speech'], 2)
        self.assertEqual(summary['summary']['checked'], 3)
        self.assertEqual(summary['summary']['errors'], 0)
        self.assertLessEqual({'audio_seconds', 'elapsed_seconds', 'cpu_seconds', 'peak_memory_mib'},
                             summary['summary'].keys())
        self.assertEqual(list(self.db.iterdump()), before)

    @unittest.skipUnless(has_flite(), 'FFmpeg cannot synthesize speech here')
    def test_worker_transcribes_speech_and_skips_noise(self):
        videos = [self.add_job('1', f"flite=text='{WORDS}':voice=slt,adelay=4000,apad", status='pending'),
                  self.add_job('2', 'anoisesrc=color=pink:amplitude=0.3:r=48000:seed=1', status='pending')]
        subgen, admission = Mock(), Mock()
        admission.deferred.return_value = None
        subgen.detect.return_value = 'en'
        subgen.english.return_value = b'1\n00:00:05,000 --> 00:00:06,000\nThank you.\n'
        config = replace(subtitle_worker.Config.from_env(), backfill_interval=0)
        worker = subtitle_worker.Worker(self.db, subtitle_files.Media((self.root,), self.sentinel), config, admission,
                                        subgen, Event(), stable_seconds=0, cleanup_grace=300)
        with self.db:
            self.db.execute("INSERT INTO settings(key, value) VALUES ('subtitle_backfill', '1')")
        for _ in videos:
            worker.run_once()
        self.assertEqual(self.db.execute('SELECT status, skip_reason FROM subtitle_jobs ORDER BY file_id').fetchall(),
                         [('finished', None), ('skipped', 'little_speech')])
        self.assertEqual(subgen.english.call_count, 1)
        self.assertEqual([video.with_suffix('.en.srt').exists() for video in videos], [True, False])

    def test_counts_speech_by_window(self):
        size = subtitle_speech.detector().window_size_samples
        scores = [0.1, 0.6, 0.9, 0.2, 0.7]

        class Detector:
            window_size_samples = size

            def process(self, samples):
                assert len(samples) == size
                return scores.pop(0)

        self.add_job('1', f'anullsrc=r=16000:cl=mono,atrim=end_sample={size * 5 - 10}')
        with patch.object(subtitle_speech, 'detector', return_value=Detector()):
            row, _ = self.check('--all')
        window = size / 16_000
        self.assertEqual(scores, [])
        self.assertAlmostEqual(row['speech_seconds'], 3 * window, delta=0.06)
        self.assertAlmostEqual(row['confident_seconds'], window, delta=0.06)
        self.assertAlmostEqual(row['longest_seconds'], 2 * window, delta=0.06)

    def test_one_bad_file_does_not_stop_the_check(self):
        self.add_job('1')
        self.add_job('2').unlink()
        self.add_job('3', 'anullsrc=r=48000')
        bad, missing, good, summary = self.check('--all')
        self.assertIn('error', bad)
        self.assertIn('error', missing)
        self.assertEqual(good['speech_seconds'], 0)
        self.assertEqual((summary['summary']['checked'], summary['summary']['errors']), (3, 2))

    def test_decoder_failure_is_an_error_rather_than_no_speech(self):
        self.add_job('1', 'anullsrc=r=48000')
        with patch.object(subgen_client, 'select_audio', return_value=(7, 20.0, 0)):
            row, _ = self.check('--all')
        self.assertIn('error', row)
        self.assertNotIn('speech_seconds', row)

    def test_stalled_decoder_is_stopped(self):
        self.add_job('1', 'anullsrc=r=48000')
        with patch.object(subgen_client, 'EXTRACT_TIMEOUT', 0):
            row, _ = self.check('--all')
        self.assertIn('error', row)

    def test_selection(self):
        for file_id, language in (('1', 'nn'), ('2', 'en'), ('3', 'nn')):
            self.add_job(file_id, 'anullsrc=r=48000', language=language)
        self.add_job('4', 'anullsrc=r=48000', status='failed')
        self.assertEqual([row.get('file_id') for row in self.check('--language', 'nn')], ['1', '3', None])
        self.assertEqual([row.get('file_id') for row in self.check('--file-id', '2')], ['2', None])
        self.assertEqual([row.get('file_id') for row in self.check('--all', '--limit', '1')], ['1', None])
        with self.assertRaises(SystemExit), patch('sys.stderr', StringIO()):
            self.check()

    def test_missing_detector_is_explained(self):
        self.add_job('1', 'anullsrc=r=48000')
        with patch.dict('sys.modules', {'silero_vad_lite': None}), self.assertRaisesRegex(SystemExit, 'x86_64'):
            self.check('--all')


if __name__ == '__main__':
    unittest.main()
