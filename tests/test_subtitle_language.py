from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

import automation
import subgen_client
import subtitle_language
import subtitle_maintenance
import subtitle_queue


MEDIA = {'format': {'duration': '600'}, 'streams': [
    {'index': 0, 'codec_type': 'video'}, {'index': 1, 'codec_type': 'audio'},
]}


class SubtitleLanguageTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.temp / 'media'
        self.root.mkdir()
        self.sentinel = self.root / '.ready'
        self.sentinel.touch()
        self.db_path = self.temp / 'state.db'
        self.enterContext(patch.multiple(automation, DB_PATH=self.db_path, ROOTS=(self.root,),
                                         MEDIA_SENTINEL=self.sentinel, SUBTITLES_ENABLED=True))
        self.db = self.enterContext(closing(automation.database()))
        self.admission = Mock()
        self.admission.deferred.return_value = None
        self.subgen = Mock()
        self.enterContext(patch.object(subgen_client, 'Admission', return_value=self.admission))
        self.enterContext(patch.object(subgen_client, 'Subgen', return_value=self.subgen))
        self.enterContext(patch.object(subgen_client, 'probe_media', return_value=MEDIA))
        self.extract = self.enterContext(patch.object(subgen_client, 'extract'))
        subtitle_queue.set_pause(self.db, 'all')

    def add_job(self, file_id, language, *, status='finished', listed=1):
        path = self.root / f'private-fixture-{file_id}.mkv'
        path.write_bytes(b'disposable media')
        with self.db:
            self.db.execute('''
                INSERT INTO subtitle_jobs
                    (file_id, path, imported_at, modified_at, size, backfill, listed, status, language)
                VALUES (?, ?, 1, 'fixture', 16, 1, ?, ?, ?)
            ''', (file_id, str(path), listed, status, language))
        return path

    def check(self, *args):
        output = StringIO()
        with redirect_stdout(output):
            subtitle_maintenance.main(['check-language', *args], db_path=self.db_path)
        self.assertNotIn('private-fixture', output.getvalue())
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def state(self):
        return list(self.db.iterdump())

    def test_reports_each_sample_and_a_summary_without_changing_state(self):
        for file_id in '1234':
            self.add_job(file_id, 'nn')
        self.add_job('5', 'en')
        self.add_job('6', 'nn', listed=0)
        self.add_job('7', 'nn', status='pending')
        self.subgen.detect.side_effect = [
            'nn', 'en', 'en', *['nn'] * 6, 'nn', 'es', 'en', 'nn', 'nn', 'nn', 'en', 'nn', 'en',
        ]
        before = self.state()
        *files, summary = self.check('--language', 'nn')
        self.assertEqual([(row['file_id'], row['samples'], row['result'], row['agreed']) for row in files], [
            ('1', ['nn', 'en', 'en'], 'en', True), ('2', ['nn'] * 6, 'nn', False),
            ('3', ['nn', 'es', 'en', 'nn', 'nn', 'nn'], 'es', False), ('4', ['en', 'nn', 'en'], 'en', True),
        ])
        self.assertEqual(summary, {'summary': {'checked': 4, 'same': 0, 'different': 2, 'unclear': 2, 'errors': 0}})
        self.assertEqual(self.state(), before)

    def test_needs_all_subtitle_work_paused_and_idle(self):
        self.add_job('1', 'nn')
        subtitle_queue.set_pause(self.db, 'backfill')
        with self.assertRaisesRegex(SystemExit, 'Pause all subtitle work'):
            self.check('--language', 'nn')
        subtitle_queue.set_pause(self.db, 'all')
        self.add_job('2', 'en', status='running')
        with self.assertRaisesRegex(SystemExit, 'running subtitle'):
            self.check('--language', 'nn')
        self.subgen.detect.assert_not_called()

    def test_waits_out_an_interrupted_subgen_request(self):
        self.add_job('1', 'nn')
        with self.db:
            subtitle_queue.hold_inference(self.db, time.time() + 600)
        with self.assertRaisesRegex(SystemExit, 'interrupted Subgen request'):
            self.check('--language', 'nn')
        self.subgen.detect.assert_not_called()

    def test_stops_when_subtitle_work_resumes(self):
        self.add_job('1', 'nn')
        self.add_job('2', 'nn')

        def resume(_):
            subtitle_queue.set_pause(self.db, 'none')
            return 'en'

        self.subgen.detect.side_effect = resume
        with self.assertRaisesRegex(SystemExit, 'Pause all subtitle work'):
            self.check('--language', 'nn')
        self.assertEqual(self.subgen.detect.call_count, 3)

    def test_one_bad_file_does_not_stop_the_check(self):
        self.add_job('1', 'nn').unlink()
        self.add_job('2', 'nn')
        self.add_job('3', 'nn')
        undetected = subgen_client.SubgenError('und')
        self.subgen.detect.side_effect = [undetected, 'en', 'en', *[undetected] * 6]
        missing, partial, silent, summary = self.check('--language', 'nn')
        self.assertIn('error', missing)
        self.assertEqual((partial['samples'], partial['result']), ([None, 'en', 'en'], 'en'))
        self.assertIn('error', silent)
        self.assertEqual(summary['summary']['errors'], 2)

    def test_subgen_timeout_stops_further_requests(self):
        self.add_job('1', 'nn')
        self.add_job('2', 'nn')
        self.subgen.detect.side_effect = subgen_client.SubgenTimeout('interrupted')
        with self.assertRaisesRegex(SystemExit, 'interrupted'):
            self.check('--language', 'nn')
        self.assertEqual(self.subgen.detect.call_count, 1)

    def test_waits_for_memory_and_gives_up_after_the_limit(self):
        self.add_job('1', 'nn')
        self.subgen.detect.return_value = 'en'
        with patch.object(subtitle_language, 'time') as clock:
            clock.time.return_value = time.time()
            clock.monotonic.side_effect = [0, 15]
            self.admission.deferred.side_effect = ['low memory', None, None, None]
            self.assertEqual(self.check('--language', 'nn')[-1]['summary']['different'], 1)
            clock.monotonic.side_effect = [0, 601]
            self.admission.deferred.side_effect = None
            self.admission.deferred.return_value = 'low memory'
            with self.assertRaisesRegex(SystemExit, 'low memory'):
                self.check('--language', 'nn')

    def test_result_matches_the_worker_when_english_is_heard_first(self):
        self.add_job('1', 'en')
        self.subgen.detect.side_effect = ['en', 'es', 'es']
        self.assertEqual(self.check('--language', 'en')[0]['result'], 'en')

    def test_selection_by_file_and_limit(self):
        for file_id in '123':
            self.add_job(file_id, 'nn')
        self.subgen.detect.return_value = 'nn'
        self.assertEqual([row.get('file_id') for row in self.check('--file-id', '2')], ['2', None])
        self.assertEqual([row.get('file_id') for row in self.check('--language', 'nn', '--limit', '1')], ['1', None])
        with self.assertRaises(SystemExit), patch('sys.stderr', StringIO()):
            self.check()


if __name__ == '__main__':
    unittest.main()
