import time
import unittest
from unittest.mock import patch

import subtitle_queue
import subtitle_regenerate
import subtitle_requests
import subtitle_status
import test_subtitle_regenerate
from test_subtitle_regenerate import NEW, OLD


class SubtitleRequestTests(test_subtitle_regenerate.CaptionFixture):
    """Requests from the plugin, carried out by the worker while other work continues."""

    def setUp(self):
        super().setUp()
        subtitle_queue.set_pause(self.db, 'none')

    def add(self, action, file_id='1'):
        return subtitle_requests.add(self.db, self.media, None, file_id, action, now=time.time())

    def record(self, file_id='1'):
        record, = subtitle_status.files(self.db, self.media, [file_id], manage=True)
        return record

    def rows(self):
        return self.db.execute('SELECT file_id, action, result FROM subtitle_requests ORDER BY file_id').fetchall()

    def hold_jobs(self):
        """Keep the worker from claiming jobs, so that only requests are carried out."""
        return patch.object(subtitle_queue, 'claim', return_value=None)

    def test_remove_and_restore(self):
        self.add_finished()
        self.assertEqual(self.record()['actions'], ['remove', 'regenerate'])
        self.assertIsNone(self.add('remove'))
        self.assertTrue(self.caption().exists())
        self.assertEqual(self.record()['request'], dict(action='remove', reason=None, waits_for='worker'))
        self.assertEqual(self.record()['actions'], [])
        self.worker.run_once()
        self.assertFalse(self.caption().exists())
        self.assertEqual(self.job(), ('skipped', 2, 'nn', None, 'caption_removed'))
        self.assertEqual(self.db.execute('SELECT kind, target FROM tasks').fetchall(),
                         [('caption_scan', str(self.root))])
        self.assertEqual((self.record()['actions'], self.record()['request']), (['restore'], None))
        self.assertIsNone(self.add('restore'))
        self.worker.run_once()
        self.assertEqual(self.caption().read_bytes(), OLD)
        self.assertEqual(self.job()[0], 'finished')
        self.assertEqual(self.rows(), [])
        self.assertFalse(self.backups())

    def test_regenerate_queues_the_video_again(self):
        self.add_finished()
        self.assertIsNone(self.add('regenerate'))
        with self.hold_jobs():
            self.worker.run_once()
        self.assertFalse(self.caption().exists())
        self.assertEqual(self.job(), ('pending', 0, None, None, None))
        self.assertEqual(self.record()['actions'], ['restore'])
        self.replace_caption(NEW)
        self.assertEqual(self.record()['actions'], ['remove', 'regenerate', 'restore'])
        self.add('restore')
        self.worker.run_once()
        self.assertEqual(self.caption().read_bytes(), OLD)

    def test_regenerate_keeps_the_old_caption_while_paused(self):
        self.add_finished()
        self.add('regenerate')
        for scope in ('all', 'backfill'):
            subtitle_queue.set_pause(self.db, scope)
            self.worker.run_once()
            self.assertTrue(self.caption().exists())
            self.assertEqual(self.record()['request']['waits_for'], 'pause')
        with self.db:
            self.db.execute('UPDATE subtitle_jobs SET backfill=0')
        self.assertEqual(self.record()['request']['waits_for'], 'worker')
        with self.hold_jobs():
            self.worker.run_once()
        self.assertFalse(self.caption().exists())

    def test_remove_works_while_paused(self):
        self.add_finished()
        subtitle_queue.set_pause(self.db, 'all')
        self.add('remove')
        self.assertEqual(self.record()['request']['waits_for'], 'worker')
        self.worker.run_once()
        self.assertFalse(self.caption().exists())

    def test_a_request_waits_for_the_current_video(self):
        self.add_finished('1')
        self.add_finished('2', publish=False, status='running')
        with self.db:
            self.db.execute("UPDATE subtitle_jobs SET lease_until=? WHERE file_id='2'", (time.time() + 60,))
        self.add('remove')
        self.assertEqual(self.record()['request']['waits_for'], 'video')
        self.assertEqual(self.record('2')['actions'], [])

    def test_impossible_actions_are_refused_and_not_stored(self):
        self.add_finished('1')
        self.assertEqual(self.add('restore'), 'no_saved_caption')
        self.assertEqual(self.add('remove', '9'), 'not_listed')
        self.assertEqual(self.add('cancel'), 'nothing_to_cancel')
        self.caption().write_bytes(OLD + b'edit')
        self.assertEqual(self.record()['actions'], [])
        for action in ('remove', 'regenerate'):
            self.assertEqual(self.add(action), 'caption_edited_or_missing')
        self.assertEqual(self.rows(), [])

    def test_a_waiting_request_can_be_cancelled_or_replaced(self):
        self.add_finished()
        self.add('remove')
        self.assertIsNone(self.add('regenerate'))
        self.assertEqual(self.rows(), [('1', 'regenerate', None)])
        self.assertIsNone(self.add('cancel'))
        self.worker.run_once()
        self.assertTrue(self.caption().exists())
        self.assertEqual(self.record()['actions'], ['remove', 'regenerate'])

    def test_a_caption_edited_after_the_request_is_kept(self):
        self.add_finished()
        self.add('remove')
        self.caption().write_bytes(OLD + b'edit')
        self.worker.run_once()
        self.assertEqual(self.caption().read_bytes(), OLD + b'edit')
        self.assertEqual(self.record()['request'],
                         dict(action='remove', reason='caption_edited_or_missing', waits_for=None))
        with self.db:
            self.db.execute('UPDATE subtitle_requests SET finished_at=finished_at-?', (subtitle_requests.KEEP_SECONDS,))
        self.assertIsNone(self.record()['request'])
        self.worker.run_once()
        self.assertEqual(self.rows(), [])

    def test_an_error_stops_neither_other_requests_nor_the_queue(self):
        self.add_finished('1')
        self.add_finished('2')
        self.add('remove', '1')
        self.add('remove', '2')
        original = subtitle_regenerate.remove

        def fail_once(db, media, file_id, **options):
            if file_id == '1':
                raise RuntimeError('fixture')
            return original(db, media, file_id, **options)

        with (patch.object(subtitle_regenerate, 'remove', fail_once), self.hold_jobs() as claim,
              self.assertLogs(level='ERROR')):
            self.worker.run_once()
        claim.assert_called_once()
        self.assertEqual(self.rows(), [('1', 'remove', 'failed')])
        self.assertFalse(self.caption('2').exists())

    def test_requests_wait_for_the_media_storage(self):
        self.add_finished()
        self.add('remove')
        self.sentinel.unlink()
        self.worker.run_once()
        self.assertEqual(self.rows(), [('1', 'remove', None)])
        self.sentinel.touch()
        self.worker.run_once()
        self.assertFalse(self.caption().exists())

    def test_the_request_ends_together_with_the_change(self):
        """A restart right after the change must not repeat it."""
        self.add_finished()
        for action, run in (('remove', subtitle_regenerate.remove), ('restore', subtitle_regenerate.restore)):
            self.assertIsNone(self.add(action))
            run(self.db, self.media, '1', apply=True, in_worker=True)
            self.assertEqual(self.rows(), [])
        self.worker.run_once()
        self.add('regenerate')
        subtitle_regenerate.regenerate(self.db, self.media, None, '1', apply=True, in_worker=True)
        self.assertEqual(self.rows(), [])

    def test_a_newer_request_survives_the_one_being_carried_out(self):
        self.add_finished()
        self.add('remove')
        original = subtitle_regenerate.save

        def click_meanwhile(db, *args):
            original(db, *args)
            with db:
                db.execute("UPDATE subtitle_requests SET action='regenerate'")

        with patch.object(subtitle_regenerate, 'save', click_meanwhile):
            self.worker.run_once()
        self.assertEqual(self.rows(), [('1', 'regenerate', None)])

    def test_files_offer_nothing_when_changes_are_off(self):
        self.add_finished()
        record, = subtitle_status.files(self.db, self.media, ['1'])
        self.assertEqual((record['actions'], record['request']), ([], None))


if __name__ == '__main__':
    unittest.main()
