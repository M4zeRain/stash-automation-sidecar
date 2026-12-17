from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import automation
import subtitle_files
import subtitle_maintenance
import subtitle_queue
import subtitle_requeue


class SubtitleRequeueTests(unittest.TestCase):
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

    def add_job(self, file_id, *, status='failed', reason=None, error=None, backfill=1, listed=1):
        path = self.root / f'private-fixture-{file_id}.mkv'
        path.write_bytes(b'disposable media')
        with self.db:
            self.db.execute('''
                INSERT INTO subtitle_jobs
                    (file_id, path, imported_at, modified_at, size, backfill, listed, status,
                     attempts, last_error, skip_reason, language, signature, stable_since)
                VALUES (?, ?, 1, 'fixture', 16, ?, ?, ?, 4, ?, ?, 'en', 'signature', 2)
            ''', (file_id, str(path), backfill, listed, status, error, reason))
        return path

    def cli(self, *args):
        output = StringIO()
        with redirect_stdout(output):
            subtitle_maintenance.main(list(args), db_path=self.db_path)
        return output.getvalue()

    def test_preview_selects_exact_matches_without_changing_or_exposing_media(self):
        self.add_job('1', error='invalid interval')
        self.add_job('2', error='invalid interval', backfill=0)
        self.add_job('3', error='invalid interval', listed=0)
        self.add_job('4', error='other error')
        output = self.cli('requeue', '--status', 'failed', '--reason', 'invalid interval', '--backfill-only')
        self.assertIn('Dry run. 1 jobs eligible', output)
        self.assertIn('file_id=1 previous_status=failed', output)
        self.assertNotIn('private-fixture', output)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM subtitle_jobs WHERE status='failed'").fetchone(), (4,))
        self.assertFalse(list(self.temp.glob('*.subtitle-backup-*.db')))

    def test_apply_requires_pause_without_active_claims_or_staged_outputs(self):
        video = self.add_job('1')
        with self.assertRaisesRegex(SystemExit, 'Pause all'):
            self.cli('requeue', '--file-id', '1', '--apply')
        self.add_job('2', status='running')
        subtitle_queue.set_pause(self.db, 'all')
        with self.assertRaisesRegex(SystemExit, 'running subtitle claims'):
            self.cli('requeue', '--file-id', '1', '--apply')
        with self.db:
            self.db.execute("UPDATE subtitle_jobs SET status='finished' WHERE file_id='2'")
        media = subtitle_files.Media((self.root,), self.sentinel)
        with media.directory(self.root) as fd:
            signature = subtitle_files.signature(fd, video.name)
            subtitle_files.stage(self.db, media, fd, video, signature, b'fixture staged output')
        with self.assertRaisesRegex(SystemExit, 'staged subtitle outputs'):
            self.cli('requeue', '--file-id', '1', '--apply')
        self.assertFalse(list(self.temp.glob('*.subtitle-backup-*.db')))

    def test_apply_backs_up_before_resetting_only_selected_jobs(self):
        self.add_job('1', error='invalid interval')
        self.add_job('2', error='unrelated')
        subtitle_queue.set_pause(self.db, 'all')
        output = self.cli('requeue', '--file-id', '1', '--apply')
        self.assertIn('Requeued 1 subtitle jobs.', output)
        select = 'SELECT file_id, status, attempts, last_error, language, signature FROM subtitle_jobs ORDER BY file_id'
        self.assertEqual(self.db.execute(select).fetchall(), [
            ('1', 'pending', 0, None, 'en', 'signature'),
            ('2', 'failed', 4, 'unrelated', 'en', 'signature'),
        ])
        backup, = self.temp.glob('*.subtitle-backup-*.db')
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        with closing(sqlite3.connect(f'{backup.as_uri()}?mode=ro', uri=True)) as snapshot:
            self.assertEqual(snapshot.execute(select).fetchall(), [
                ('1', 'failed', 4, 'invalid interval', 'en', 'signature'),
                ('2', 'failed', 4, 'unrelated', 'en', 'signature'),
            ])

    def test_skipped_requeue_is_selective_and_protects_no_speech(self):
        self.add_job('1', status='skipped', reason='no_usable_subtitle_cues')
        self.add_job('2', status='skipped', error='Subgen returned no subtitle cues')
        self.add_job('3', status='skipped', reason='no_audio')
        self.add_job('4', status='skipped', reason='existing_embedded_caption')
        subtitle_queue.set_pause(self.db, 'all')
        with self.assertRaisesRegex(SystemExit, 'requires a reason or file ID'):
            self.cli('requeue', '--status', 'skipped', '--apply')
        self.assertIn('Requeued 0 subtitle jobs', self.cli('requeue', '--file-id', '1', '--file-id', '2',
                                                          '--file-id', '3', '--apply'))
        self.assertIn('Requeued 1 subtitle jobs',
                      self.cli('requeue', '--status', 'skipped', '--reason', 'existing_embedded_caption', '--apply'))
        self.assertEqual(self.db.execute('SELECT file_id, status FROM subtitle_jobs ORDER BY file_id').fetchall(),
                         [('1', 'skipped'), ('2', 'skipped'), ('3', 'skipped'), ('4', 'pending')])

    def test_refuses_to_overwrite_an_existing_backup(self):
        self.add_job('1')
        subtitle_queue.set_pause(self.db, 'all')
        backup = self.temp / 'keep.db'
        backup.write_bytes(b'preexisting')
        with self.assertRaisesRegex(SystemExit, 'File exists'):
            self.cli('requeue', '--file-id', '1', '--apply', '--backup', str(backup))
        self.assertEqual(backup.read_bytes(), b'preexisting')
        self.assertEqual(self.db.execute('SELECT status, attempts FROM subtitle_jobs').fetchone(), ('failed', 4))

    def test_audit_reports_extractable_tracks_and_preserves_known_no_speech(self):
        self.add_job('1', status='skipped')
        self.add_job('2', status='skipped', reason='no_audio')
        self.add_job('3', status='skipped', reason='existing_embedded_caption', listed=0)
        self.add_job('4', status='skipped', reason='existing_embedded_caption')
        text = {'streams': [{'index': 2, 'codec_type': 'subtitle', 'codec_name': 'subrip', 'tags': {'language': 'eng'}}]}
        bitmap = {'streams': [{'index': 2, 'codec_type': 'subtitle', 'codec_name': 'hdmv_pgs_subtitle'}]}
        with patch.object(subtitle_requeue.subgen_client, 'probe_media', side_effect=[text, bitmap]) as probe:
            output = self.cli('audit-embedded')
        self.assertEqual(output.splitlines(), ['file_id=1 extractable en', 'file_id=4 no_eligible_embedded_caption'])
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM subtitle_jobs WHERE status='skipped'").fetchone(), (4,))

    def test_queue_summary_counts_only_listed_jobs_and_preserves_state(self):
        self.add_job('1', status='finished')
        self.add_job('2', status='finished')
        self.add_job('3', status='skipped', listed=0)
        self.add_job('4', status='pending')
        self.add_job('5', status='running', backfill=0)
        with self.db:
            self.db.execute("INSERT INTO settings VALUES ('subtitle_backfill', '1')")
        before = self.db.execute('SELECT * FROM subtitle_jobs ORDER BY file_id').fetchall()
        self.assertEqual(self.cli('queue').splitlines(), [
            'queue_backfill=1',
            'new_imports running 1',
            'backfill finished 2',
            'backfill pending 1',
        ])
        self.assertEqual(self.db.execute('SELECT * FROM subtitle_jobs ORDER BY file_id').fetchall(), before)

    def test_queue_summary_reports_empty_and_uninitialized_state(self):
        self.assertEqual(self.cli('queue').splitlines(), [
            'queue_backfill=waiting_for_reconciliation', 'No listed subtitle jobs.',
        ])
        with self.db:
            self.db.execute('DROP TABLE subtitle_jobs')
        self.assertEqual(self.cli('queue'), 'Subtitle queue has not been initialized.\n')

    def test_job_listing_includes_protected_and_historical_skips_without_changing_state(self):
        self.add_job('1', status='skipped', reason='no_audio', backfill=0)
        self.add_job('2', status='skipped', error='Subgen returned no subtitle cues')
        self.add_job('3', status='skipped', listed=0)
        self.add_job('4', status='failed', error='invalid interval')
        before = self.db.execute('SELECT * FROM subtitle_jobs ORDER BY file_id').fetchall()

        output = self.cli('jobs', '--status', 'skipped')
        self.assertNotIn('private-fixture', output)
        self.assertEqual(list(map(json.loads, output.splitlines())), [
            dict(file_id='1', status='skipped', origin='new_imports', attempts=4,
                 skip_reason='no_audio', last_error=None, detected_language='en'),
            dict(file_id='2', status='skipped', origin='backfill', attempts=4,
                 skip_reason=None, last_error='Subgen returned no subtitle cues', detected_language='en'),
        ])
        self.assertEqual(json.loads(self.cli('jobs', '--status', 'skipped', '--backfill-only'))['file_id'], '2')
        self.assertEqual(json.loads(self.cli('jobs', '--status', 'failed'))['last_error'], 'invalid interval')
        self.assertEqual(self.db.execute('SELECT * FROM subtitle_jobs ORDER BY file_id').fetchall(), before)

    def test_job_scene_lookup_is_opt_in_and_keeps_jobs_for_removed_or_replaced_files(self):
        paths = {file_id: self.add_job(file_id) for file_id in ('1', '2', '3')}
        responses = [
            {'findFiles': {'files': [{'id': '1', 'scenes': [{'id': '801'}, {'id': '301'}]}]}},
            {'findFiles': {'files': []}},
            {'findFiles': {'files': [{'id': '99', 'scenes': [{'id': '420'}]}]}},
        ]
        with patch.object(automation, 'gql', side_effect=responses) as gql:
            result = list(map(json.loads, self.cli('jobs', '--status', 'failed').splitlines()))
            self.assertTrue(all('scene_ids' not in row for row in result))
            gql.assert_not_called()
            result = list(map(json.loads, self.cli('jobs', '--status', 'failed', '--scene-ids').splitlines()))

        self.assertEqual([(row['file_id'], row['scene_ids']) for row in result], [
            ('1', ['301', '801']), ('2', []), ('3', []),
        ])
        self.assertEqual([request.args[1] for request in gql.call_args_list], [
            {'path': str(paths[file_id])} for file_id in ('1', '2', '3')
        ])

    def test_job_listing_can_filter_by_source_language_across_job_statuses(self):
        self.add_job('1', status='finished')
        self.add_job('2', status='pending')
        self.add_job('3', status='finished')
        self.add_job('4', status='finished', listed=0)
        self.add_job('5', status='finished')
        with self.db:
            self.db.execute("UPDATE subtitle_jobs SET language='fr' WHERE file_id IN ('1', '2', '4')")
            self.db.execute("UPDATE subtitle_jobs SET language=NULL WHERE file_id='5'")

        result = list(map(json.loads, self.cli('jobs', '--language', 'FR').splitlines()))
        self.assertEqual([(row['file_id'], row['status'], row['detected_language']) for row in result], [
            ('1', 'finished', 'fr'), ('2', 'pending', 'fr'),
        ])
        self.assertEqual(json.loads(self.cli('jobs', '--language', 'fr', '--status', 'finished'))['file_id'], '1')
        finished = list(map(json.loads, self.cli('jobs', '--status', 'finished').splitlines()))
        self.assertIsNone(next(row for row in finished if row['file_id'] == '5')['detected_language'])

    def test_pending_job_listing_shows_retry_time_only_for_pending_jobs(self):
        self.add_job('1', status='pending', error='waiting for stable media')
        self.add_job('2', status='pending')
        self.add_job('3', status='failed')
        with self.db:
            self.db.execute("UPDATE subtitle_jobs SET retry_at=60.25 WHERE file_id IN ('1', '3')")

        results = list(map(json.loads, self.cli('jobs', '--status', 'pending').splitlines()))
        self.assertEqual([(job['file_id'], job['retry_at'], job['last_error']) for job in results], [
            ('1', '1970-01-01T00:01:00.250000+00:00', 'waiting for stable media'),
            ('2', None, None),
        ])
        self.assertNotIn('retry_at', json.loads(self.cli('jobs', '--status', 'failed')))

    def test_queue_timing_reports_active_and_elapsed_backfill_cooldown(self):
        with patch.dict('os.environ', AUTOMATION_SUBTITLE_BACKFILL_INTERVAL_SECONDS='180'):
            self.assertIn('last_backfill_inference=none backfill_cooldown_until=none', self.cli('queue', '--timing'))
            with self.db:
                self.db.execute("INSERT INTO settings VALUES ('subtitle_backfill_at', '60')")
            with patch.object(subtitle_maintenance.time, 'time', return_value=200):
                self.assertIn('backfill_interval_seconds=180', self.cli('queue', '--timing'))
                self.assertIn(
                    'last_backfill_inference=1970-01-01T00:01:00+00:00 '
                    'backfill_cooldown_until=1970-01-01T00:04:00+00:00',
                    self.cli('queue', '--timing'),
                )
            with patch.object(subtitle_maintenance.time, 'time', return_value=240):
                self.assertIn('backfill_cooldown_until=none', self.cli('queue', '--timing'))
        self.assertNotIn('backfill_interval_seconds', self.cli('queue'))
