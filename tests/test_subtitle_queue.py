from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import automation
import subtitle_maintenance
import subtitle_queue


BASELINE = datetime.fromisoformat('2000-01-10T00:00:00+00:00').timestamp()


class SubtitleQueueTests(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(TemporaryDirectory()))
        self.root = temp / 'media'
        self.root.mkdir()
        self.sentinel = self.root / '.ready'
        self.sentinel.touch()
        self.enterContext(patch.multiple(
            automation, DB_PATH=temp / 'state.db', ROOTS=(self.root,),
            MEDIA_SENTINEL=self.sentinel, SUBTITLES_ENABLED=True, SUBTITLE_BACKFILL=False,
        ))
        self.db = self.enterContext(closing(automation.database()))

    def video(self, file_id, day, *, path=None, size=100):
        timestamp = f'2000-01-{day:02d}T00:00:00Z'
        return {
            'id': file_id,
            'path': str(path or self.root / f'{file_id}.mkv'),
            'created_at': timestamp,
            'mod_time': timestamp,
            'size': size,
        }

    def discover(self, *videos, now=BASELINE, backfill=False, **options):
        scenes = [{'files': [video]} for video in videos]
        subtitle_queue.discover(self.db, scenes, (self.root,), now=now, backfill=backfill, **options)

    def claim(self, now=BASELINE):
        return subtitle_queue.claim(self.db, now=now, lease_seconds=60)

    def test_existing_library_and_later_imports_use_file_import_time(self):
        oldest = self.video('oldest', 1)
        recent = self.video('recent', 7)
        self.discover(oldest, recent)
        self.assertIsNone(self.claim())

        new = self.video('new', 11)
        newest = self.video('newest', 12)
        now = BASELINE + 3 * 86400
        self.discover(oldest, newest, recent, new, now=now, backfill=True)
        for expected in ('newest', 'new', 'recent', 'oldest'):
            job = self.claim(now)
            self.assertEqual(job.file_id, expected)
            self.assertTrue(subtitle_queue.settle(self.db, job, now=now, status='finished'))
        self.assertIsNone(self.claim(now))

    def test_backfill_can_be_paused_without_blocking_a_new_import(self):
        existing = self.video('existing', 9)
        self.discover(existing, backfill=True)
        new = self.video('new', 11)
        now = BASELINE + 2 * 86400
        self.discover(existing, new, now=now)
        job = self.claim(now)
        self.assertEqual(job.file_id, 'new')
        self.assertTrue(subtitle_queue.settle(self.db, job, now=now, status='finished'))
        self.assertIsNone(self.claim(now))

        with closing(automation.database()) as restarted:
            subtitle_queue.discover(restarted, [{'files': [existing, new]}], (self.root,), now=now, backfill=True)
            job = subtitle_queue.claim(restarted, now=now, lease_seconds=60)
            self.assertEqual(job.file_id, 'existing')

    def test_operator_pause_drains_backfill_and_keeps_new_imports_eligible(self):
        self.discover(self.video('oldest', 7), self.video('newest', 9), backfill=True)
        active = self.claim()
        self.discover(self.video('oldest', 7), self.video('newest', 9), self.video('new', 11), backfill=True)
        with closing(automation.database()) as operator:
            subtitle_queue.set_pause(operator, 'backfill')
            self.assertIsNone(self.claim())
            with patch('builtins.print') as output:
                subtitle_maintenance.report(operator, BASELINE)
            output.assert_called_once_with('pause=backfill state=draining active=1 active_backfill=1 staged=0')
            self.assertTrue(subtitle_queue.settle(self.db, active, now=BASELINE, status='finished'))
            new = self.claim()
            self.assertEqual(new.file_id, 'new')
            with patch('builtins.print') as output:
                subtitle_maintenance.report(operator, BASELINE)
            output.assert_called_once_with('pause=backfill state=paused active=1 active_backfill=0 staged=0')
            subtitle_queue.settle(self.db, new, now=BASELINE, status='finished')
            self.assertIsNone(self.claim())
            subtitle_queue.set_pause(operator, 'none')
        self.assertEqual(self.claim().file_id, 'oldest')

    def test_cli_pause_all_persists_without_restarting_worker(self):
        self.discover(self.video('new', 11), backfill=True)
        with patch('builtins.print') as output:
            subtitle_maintenance.main(['pause', 'all'], db_path=automation.DB_PATH)
        output.assert_called_once_with('pause=all state=paused active=0 active_backfill=0 staged=0')
        with closing(automation.database()) as restarted:
            self.assertIsNone(subtitle_queue.claim(restarted, now=BASELINE, lease_seconds=60))
        with patch('builtins.print'):
            subtitle_maintenance.main(['resume'], db_path=automation.DB_PATH)
        self.assertEqual(self.claim().file_id, 'new')

    def test_abandoned_worker_claim_is_refunded_and_remote_hold_is_preserved(self):
        self.discover(self.video('video', 9), backfill=True)
        with subtitle_queue.worker_slot(automation.DB_PATH) as previous:
            job = subtitle_queue.claim(self.db, now=BASELINE, lease_seconds=300, owner=previous)
            self.assertTrue(subtitle_queue.inference_started(self.db, job, BASELINE))
            subtitle_queue.record_language(self.db, job, 'en')
            with self.assertRaises(BlockingIOError), subtitle_queue.worker_slot(automation.DB_PATH):
                self.fail('second worker obtained the same queue lock')
            self.assertEqual(subtitle_queue.recover_abandoned(self.db, previous), 0)
        with subtitle_queue.worker_slot(automation.DB_PATH) as current:
            self.assertEqual(subtitle_queue.recover_abandoned(self.db, current), 1)
            self.assertEqual(subtitle_queue.recover_abandoned(self.db, current), 0)
            self.assertEqual(self.db.execute('SELECT status, attempts, language FROM subtitle_jobs').fetchone(),
                             ('pending', 0, 'en'))
            hold, = self.db.execute("SELECT value FROM settings WHERE key='subtitle_subgen_hold_until'").fetchone()
            self.assertEqual(float(hold), BASELINE + 300)
            self.assertFalse(subtitle_queue.settle(self.db, job, now=BASELINE + 1, status='finished'))

    def test_legacy_running_claim_is_left_to_its_original_lease(self):
        self.discover(self.video('video', 9), backfill=True)
        self.claim()
        with subtitle_queue.worker_slot(automation.DB_PATH) as owner:
            self.assertEqual(subtitle_queue.recover_abandoned(self.db, owner), 0)
            self.assertIsNone(subtitle_queue.claim(self.db, now=BASELINE + 59, lease_seconds=60, owner=owner))
            self.assertEqual(subtitle_queue.claim(self.db, now=BASELINE + 60, lease_seconds=60, owner=owner).attempts, 2)

    def test_backoff_allows_next_job_and_survives_reopen(self):
        newest = self.video('newest', 9)
        older = self.video('older', 7)
        self.discover(older, newest, backfill=True)
        job = self.claim()
        self.assertTrue(subtitle_queue.settle(
            self.db, job, now=BASELINE, status='pending', retry_at=BASELINE + 120, error='mock timeout',
        ))
        self.discover(older, newest, backfill=True)
        self.assertEqual(self.db.execute(
            'SELECT attempts, last_error FROM subtitle_jobs WHERE file_id=?', ('newest',),
        ).fetchone(), (1, 'mock timeout'))
        next_job = self.claim()
        self.assertEqual(next_job.file_id, 'older')
        self.assertTrue(subtitle_queue.settle(self.db, next_job, now=BASELINE, status='finished'))
        with closing(automation.database()) as restarted:
            self.assertIsNone(subtitle_queue.claim(restarted, now=BASELINE + 119, lease_seconds=60))
            job = subtitle_queue.claim(restarted, now=BASELINE + 120, lease_seconds=60)
            self.assertEqual((job.file_id, job.attempts), ('newest', 2))

    def test_backfill_interval_does_not_delay_new_imports(self):
        newest = self.video('newest', 9)
        older = self.video('older', 7)
        self.discover(older, newest, backfill=True)
        job = self.claim()
        self.assertEqual(job.file_id, 'newest')
        subtitle_queue.inference_started(self.db, job, BASELINE)
        subtitle_queue.settle(self.db, job, now=BASELINE, status='finished')
        self.assertIsNone(subtitle_queue.claim(self.db, now=BASELINE + 10, lease_seconds=60, backfill_interval=900))

        live = self.video('live', 11)
        self.discover(older, newest, live, now=BASELINE + 20, backfill=True)
        job = subtitle_queue.claim(self.db, now=BASELINE + 20, lease_seconds=60, backfill_interval=900)
        self.assertEqual(job.file_id, 'live')

    def test_active_claim_prevents_second_worker_and_expires_after_restart(self):
        self.discover(self.video('video', 9), backfill=True)
        original = self.claim()
        with closing(automation.database()) as restarted:
            self.assertIsNone(subtitle_queue.claim(restarted, now=BASELINE + 59, lease_seconds=60))
            replacement = subtitle_queue.claim(restarted, now=BASELINE + 60, lease_seconds=60)
            self.assertEqual((replacement.file_id, replacement.attempts), ('video', 2))
            self.assertNotEqual(replacement.token, original.token)
            self.assertFalse(subtitle_queue.settle(self.db, original, now=BASELINE + 61, status='finished'))
            self.assertTrue(subtitle_queue.settle(restarted, replacement, now=BASELINE + 61, status='finished'))

    def test_rediscovery_preserves_finished_job_but_changed_video_is_eligible(self):
        video = self.video('video', 9)
        self.discover(video, video, backfill=True)
        job = self.claim()
        self.assertTrue(subtitle_queue.settle(self.db, job, now=BASELINE, status='finished'))
        self.discover(video, backfill=True)
        self.assertIsNone(self.claim())

        changed = self.video('video', 9, size=200)
        self.discover(changed, backfill=True)
        job = self.claim()
        self.assertEqual((job.file_id, job.attempts), ('video', 1))

    def test_a_removed_caption_stays_removed_when_only_the_path_changes(self):
        def job():
            return self.db.execute('SELECT path, status, skip_reason FROM subtitle_jobs').fetchone()

        def skip(reason):
            with self.db:
                self.db.execute("UPDATE subtitle_jobs SET status='skipped', skip_reason=?", (reason,))

        self.discover(self.video('1', 1))
        skip('caption_removed')
        self.discover(self.video('1', 1, path=str(self.root / 'renamed.mkv')))
        self.assertEqual(job(), (str(self.root / 'renamed.mkv'), 'skipped', 'caption_removed'))
        self.discover(self.video('1', 1, path=str(self.root / 'renamed.mkv'), size=200))
        self.assertEqual(job()[1:], ('pending', None))
        skip('little_speech')
        self.discover(self.video('1', 1, path=str(self.root / 'again.mkv'), size=200))
        self.assertEqual(job()[1:], ('pending', None))

    def test_a_finished_video_stays_finished_when_its_caption_followed_a_rename(self):
        def job():
            return self.db.execute('SELECT path, status FROM subtitle_jobs').fetchone()

        def follow(path):
            with self.db:
                self.db.execute("UPDATE subtitle_jobs SET status='finished'")
                self.db.execute('DELETE FROM subtitle_outputs')
                self.db.execute("""
                    INSERT INTO subtitle_outputs(caption_path, video_path, signature, staging_name, device, inode,
                                                 mtime, digest, published)
                    VALUES ('caption', ?, '', '', '', '', '', '', 1)
                """, (str(path),))

        second, third = self.root / 'renamed.mkv', self.root / 'again.mkv'
        self.discover(self.video('1', 1))
        follow(second)
        self.discover(self.video('1', 1, path=second))
        self.assertEqual(job(), (str(second), 'finished'))
        # With several languages, one from elsewhere can have been left behind.
        follow(third)
        self.discover(self.video('1', 1, path=third), several_languages=True)
        self.assertEqual(job(), (str(third), 'finished'))  # Nothing would check it while backfill is off.
        follow(second)
        self.discover(self.video('1', 1, path=second), several_languages=True, backfill=True)
        self.assertEqual(job(), (str(second), 'pending'))
        follow(second)
        self.discover(self.video('1', 1, path=second))
        follow(second)
        self.discover(self.video('1', 1, path=third))
        self.assertEqual(job(), (str(third), 'pending'))
        follow(second)
        self.discover(self.video('1', 1, path=second, size=200))
        self.assertEqual(job(), (str(second), 'pending'))

    def test_unlisted_and_out_of_scope_paths_are_unclaimable(self):
        video = self.video('gone', 9)
        self.discover(video, backfill=True)
        outside = self.video('outside', 9, path=self.root.parent / 'media-other' / 'other.mkv')
        traversal = self.video('traversal', 9, path=self.root / '..' / 'other.mkv')
        self.discover(outside, traversal, backfill=True)
        self.assertIsNone(self.claim())
        self.assertEqual(self.db.execute('SELECT file_id FROM subtitle_jobs').fetchall(), [('gone',)])

    def test_sidecar_discovers_every_video_in_a_scene_without_reidentifying_it(self):
        videos = [self.video('primary', 9), self.video('secondary', 8)]
        response = {'findScenes': {'count': 1, 'scenes': [{'id': 'scene', 'files': videos}]}}
        with patch.object(automation, 'gql', return_value=response) as gql:
            automation.reconcile(self.db)
        self.assertEqual(gql.call_args.args[0], automation.SCENES_WITH_SUBTITLE_FILES)
        self.assertEqual(self.db.execute(
            'SELECT file_id FROM subtitle_jobs ORDER BY file_id',
        ).fetchall(), [('primary',), ('secondary',)])
        self.assertEqual(self.db.execute('SELECT status, path FROM scenes').fetchall(), [
            ('baseline', videos[0]['path']),
        ])
        self.assertEqual(self.db.execute('SELECT count(*) FROM tasks').fetchone()[0], 0)

    def test_missing_sentinel_holds_subtitle_discovery_but_keeps_scene_reconciliation(self):
        self.sentinel.unlink()
        video = self.video('video', 9)
        response = {'findScenes': {'count': 1, 'scenes': [{'id': 'scene', 'files': [video]}]}}
        with patch.object(automation, 'gql', return_value=response) as gql:
            automation.reconcile(self.db)
        self.assertEqual(gql.call_args.args[0], automation.SCENES)
        self.assertEqual(self.db.execute('SELECT count(*) FROM scenes').fetchone()[0], 1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM subtitle_jobs').fetchone()[0], 0)

    def test_subtitle_query_failure_falls_back_to_the_normal_scene_query(self):
        video = self.video('video', 9)
        response = {'findScenes': {'count': 1, 'scenes': [{'id': 'scene', 'files': [{'path': video['path']}]}]}}
        with (
            patch.object(automation, 'gql', side_effect=[RuntimeError('unsupported file field'), response]) as gql,
            self.assertLogs('stash-automation', 'ERROR'),
        ):
            automation.reconcile(self.db)
        self.assertEqual([call.args[0] for call in gql.call_args_list], [
            automation.SCENES_WITH_SUBTITLE_FILES, automation.SCENES,
        ])
        self.assertEqual(self.db.execute('SELECT count(*) FROM scenes').fetchone()[0], 1)
        self.assertIsNone(self.db.execute("SELECT 1 FROM settings WHERE key='subtitle_baseline'").fetchone())

    def test_subtitle_schema_is_additive_for_an_existing_state_database(self):
        previous_db = self.root.parent / 'previous.db'
        with patch.object(automation, 'DB_PATH', previous_db):
            with patch.object(automation, 'SUBTITLES_ENABLED', False), closing(automation.database()) as previous:
                automation.queue(previous, 'backup', 'database')
                self.assertIsNone(previous.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='subtitle_jobs'",
                ).fetchone())
            with closing(automation.database()) as upgraded:
                self.assertEqual(upgraded.execute('SELECT kind, status FROM tasks').fetchall(), [('backup', 'pending')])
                self.assertEqual(upgraded.execute('SELECT count(*) FROM subtitle_jobs').fetchone()[0], 0)

    def test_skip_reason_upgrade_preserves_old_skips_and_clears_on_media_change(self):
        video = self.video('video', 9)
        self.discover(video, backfill=True)
        job = self.claim()
        subtitle_queue.settle(self.db, job, now=BASELINE, status='skipped',
                              skip_reason='no_usable_subtitle_cues', error='Subgen returned no subtitle cues')
        with self.db:
            self.db.execute('ALTER TABLE subtitle_jobs DROP COLUMN skip_reason')
        with closing(automation.database()) as upgraded:
            self.assertEqual(upgraded.execute(
                'SELECT status, last_error, skip_reason FROM subtitle_jobs'
            ).fetchone(), ('skipped', 'Subgen returned no subtitle cues', None))

        changed = self.video('video', 9, size=200)
        self.discover(changed, backfill=True)
        job = self.claim()
        subtitle_queue.settle(self.db, job, now=BASELINE, status='skipped', skip_reason='existing_embedded_caption')
        self.discover(changed, backfill=True)
        self.assertEqual(self.db.execute('SELECT skip_reason FROM subtitle_jobs').fetchone(),
                         ('existing_embedded_caption',))
        self.discover(self.video('video', 9, size=300), backfill=True)
        self.assertEqual(self.db.execute('SELECT status, skip_reason FROM subtitle_jobs').fetchone(),
                         ('pending', None))
