import os
import time
import unittest
from unittest.mock import patch

import subtitle_files
import subtitle_moves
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
        self.assertEqual(self.db.execute('SELECT kind, target FROM tasks').fetchall(),
                         [('caption_scan', str(self.root))])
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

    def test_a_video_that_is_being_processed_cannot_be_restored(self):
        self.add_finished()
        self.add('regenerate')
        with self.hold_jobs():
            self.worker.run_once()
        with self.db:
            self.db.execute("UPDATE subtitle_jobs SET status='running'")
        self.assertEqual(self.record()['actions'], [])
        self.assertEqual(self.add('restore'), 'being_processed')
        self.assertEqual(self.rows(), [])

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

    def test_a_request_does_not_change_a_newer_subtitle(self):
        """After a rollback, an older release can replace the subtitle while the request waits."""
        self.add_finished()
        for action in ('remove', 'regenerate'):
            with self.subTest(action):
                self.assertIsNone(self.add(action))
                self.caption().unlink()
                with self.db:
                    self.db.execute('DELETE FROM subtitle_outputs')
                self.replace_caption(NEW)
                with self.hold_jobs():
                    self.worker.run_once()
                self.assertEqual(self.caption().read_bytes(), NEW)
                self.assertEqual(self.record()['request'],
                                 dict(action=action, reason='subtitle_changed', waits_for=None))
        self.assertIsNone(self.add('remove'))
        self.worker.run_once()
        self.assertFalse(self.caption().exists())

    def test_a_newer_request_is_kept_when_the_earlier_one_fails(self):
        self.add_finished()
        self.add('remove')

        def replaced(*args, **options):
            self.assertIsNone(self.add('regenerate'))
            raise RuntimeError('fixture')

        with patch.object(subtitle_regenerate, 'remove', replaced), self.hold_jobs(), self.assertLogs(level='ERROR'):
            self.worker.run_once()
        self.assertEqual(self.rows(), [('1', 'regenerate', None)])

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

    def interrupt(self, name):
        """Stop the worker right after a transaction that contains this SQL has been committed."""
        class Interrupted(BaseException):
            pass

        seen = []
        self.db.set_trace_callback(lambda sql: seen.append(sql))
        self.addCleanup(self.db.set_trace_callback, None)

        class Stopping:
            """A connection that stops at the first commit after the SQL was run."""
            def __init__(self, db):
                self.db = db

            def __getattr__(self, attribute):
                return getattr(self.db, attribute)

            def __enter__(self):
                return self.db.__enter__()

            def __exit__(self, *error):
                result = self.db.__exit__(*error)
                if error[0] is None and any(name in sql for sql in seen):
                    raise Interrupted
                return result

        self.worker.db = Stopping(self.db)
        with self.assertRaises(Interrupted):
            self.worker.run_once()
        self.worker.db = self.db

    def test_an_interrupted_restore_is_not_repeated(self):
        self.add_finished()
        self.add('remove')
        self.worker.run_once()
        self.add('restore')
        self.interrupt('INSERT OR REPLACE INTO subtitle_outputs')
        self.assertEqual((self.job()[0], self.rows()), ('finished', []))
        self.worker.run_once()
        self.assertEqual(self.caption().read_bytes(), OLD)
        self.assertEqual(self.record()['actions'], ['remove', 'regenerate'])

    def test_an_interrupted_swap_is_not_repeated(self):
        self.add_finished()
        self.add('regenerate')
        with self.hold_jobs():
            self.worker.run_once()
        self.replace_caption(NEW)
        self.add('restore')
        self.interrupt('INSERT OR REPLACE INTO subtitle_outputs')
        self.worker.run_once()
        self.assertEqual(self.caption().read_bytes(), OLD)
        self.assertEqual((self.job()[0], self.rows()), ('finished', []))

    def test_a_change_interrupted_after_the_file_is_gone_is_completed(self):
        for action, result in (('remove', ('skipped', 'caption_removed')), ('regenerate', ('pending', None))):
            with self.subTest(action):
                self.add_finished(action)
                self.add(action, action)
                with (patch.object(subtitle_regenerate.os, 'fsync', side_effect=KeyboardInterrupt),
                      self.assertRaises(KeyboardInterrupt)):
                    self.worker.run_once()
                self.assertFalse(self.caption(action).exists())
                self.assertEqual(self.job(action)[0], 'finished')
                with self.hold_jobs():
                    self.worker.run_once()
                self.assertEqual((self.job(action)[0], self.job(action)[4]), result)
                self.assertEqual(self.record(action)['actions'], ['restore'])
        self.assertEqual(self.rows(), [])

    def test_a_deleted_caption_without_a_copy_is_not_removed(self):
        self.add_finished()
        self.caption().unlink()
        self.assertEqual(self.record()['actions'], [])

    def click_during(self, action, click):
        """Use a button while the worker is carrying out the given action."""
        original = subtitle_regenerate.save

        def save(db, *args):
            original(db, *args)
            if clicks:
                clicks.pop()()

        clicks = [click]
        self.add(action)
        with patch.object(subtitle_regenerate, 'save', save), self.hold_jobs():
            self.worker.run_once()

    def test_a_request_cancelled_at_the_last_moment_is_not_carried_out(self):
        self.add_finished()
        for action in ('remove', 'regenerate'):
            self.click_during(action, lambda: self.assertIsNone(self.add('cancel')))
            self.assertTrue(self.caption().exists())
            self.assertEqual((self.job()[0], self.rows()), ('finished', []))
        self.add('regenerate')
        with self.hold_jobs():
            self.worker.run_once()
        self.replace_caption(NEW)
        self.click_during('restore', lambda: self.assertIsNone(self.add('cancel')))
        self.assertEqual(self.caption().read_bytes(), NEW)
        self.assertEqual((self.job()[0], self.rows()), ('finished', []))

    def test_a_replaced_request_is_not_carried_out(self):
        self.add_finished()
        self.click_during('remove', lambda: self.assertIsNone(self.add('regenerate')))
        self.assertTrue(self.caption().exists())
        self.assertEqual(self.rows(), [('1', 'regenerate', None)])
        with self.hold_jobs():
            self.worker.run_once()
        self.assertEqual((self.job()[0], self.rows()), ('pending', []))

    def prepare_swap(self):
        self.add_finished()
        self.add('regenerate')
        with self.hold_jobs():
            self.worker.run_once()
        self.replace_caption(NEW)

    def test_an_edit_made_at_the_last_moment_is_kept(self):
        self.prepare_swap()
        for action in ('remove', 'regenerate', 'restore'):
            with self.subTest(action):
                original = self.caption().read_bytes()
                state = self.caption().stat()
                self.click_during(action, lambda: self.caption().write_bytes(b'my edit'))
                self.assertEqual(self.caption().read_bytes(), b'my edit')
                self.assertEqual(self.job()[0], 'finished')
                self.assertEqual([row[1] for row in self.rows()], [action])
                self.caption().write_bytes(original)
                os.utime(self.caption(), ns=(state.st_atime_ns, state.st_mtime_ns))

    def test_a_video_that_changes_at_the_last_moment_keeps_its_subtitle(self):
        self.prepare_swap()
        path, = self.db.execute('SELECT path FROM subtitle_jobs').fetchone()

        def move():
            with self.db:
                self.db.execute('UPDATE subtitle_jobs SET path=?', (str(self.root / 'moved.mkv'),))

        for action in ('remove', 'regenerate', 'restore'):
            with self.subTest(action):
                self.click_during(action, move)
                self.assertEqual(self.caption().read_bytes(), NEW)
                self.assertEqual(self.rows(), [('1', action, None)])
                self.assertEqual(self.db.execute('SELECT published FROM subtitle_outputs').fetchall(), [(1,)])
                with self.db:
                    self.db.execute('UPDATE subtitle_jobs SET path=?', (path,))

    def test_a_refused_swap_keeps_the_current_subtitle(self):
        self.prepare_swap()
        self.click_during('restore', lambda: (self.root / 'private-fixture-1.eng.srt').write_bytes(b'another tool'))
        self.assertEqual(self.caption().read_bytes(), NEW)
        self.assertEqual(self.rows(), [('1', 'restore', 'other_caption_present')])
        self.assertEqual(self.db.execute('SELECT published FROM subtitle_outputs').fetchall(), [(1,)])

    def test_a_removed_subtitle_can_be_restored_beside_a_similar_video(self):
        self.add_finished()
        for name in ('private-fixture-1.mp4', 'private-fixture-1.1080p.mp4'):
            with self.subTest(name):
                (self.root / name).write_bytes(b'another version')
                self.assertEqual(self.record()['actions'], ['remove'])
                self.add('remove')
                self.worker.run_once()
                self.assertEqual(self.record()['actions'], ['restore'])
                self.caption().write_bytes(b'from another tool')
                self.assertEqual(self.record()['actions'], [])
                self.caption().unlink()
                self.assertIsNone(self.add('restore'))
                self.worker.run_once()
                self.assertEqual(self.caption().read_bytes(), OLD)
                self.assertEqual(self.record()['captions'][0]['language'], 'en')
                (self.root / name).unlink()

    def test_a_maintenance_command_ends_a_waiting_request(self):
        self.prepare_swap()
        self.add('restore')
        subtitle_queue.set_pause(self.db, 'all')
        self.assertIn('file_id=1 staged', self.restore('--apply'))
        for _ in range(3):
            self.worker.run_once()
        self.assertEqual(self.caption().read_bytes(), OLD)
        self.assertEqual(self.rows(), [])

    def test_a_request_waits_while_a_renamed_video_is_found_again(self):
        video = self.add_finished()
        self.add('remove')
        time.sleep(0.02)  # Let the rename change the file's ctime, as it does outside a fast test.
        renamed = video.with_name('renamed.mkv')
        video.rename(renamed)
        self.worker.run_once()
        self.assertEqual(self.record()['request'], dict(action='remove', reason=None, waits_for='media'))
        self.worker.moves = subtitle_moves.MoveLog(0)
        self.worker.moves.note(str(video), str(renamed))
        with self.db:
            self.db.execute("UPDATE subtitle_jobs SET path=?, status='pending'", (str(renamed),))
        with self.hold_jobs():
            self.worker.run_once()
        self.assertEqual(self.record()['request']['waits_for'], 'worker')
        self.worker.run_once()
        self.worker.run_once()
        self.assertFalse((self.root / 'renamed.en.srt').exists())
        self.assertEqual((self.job()[4], self.rows()), ('caption_removed', []))

    def test_a_permanent_file_error_ends_the_request(self):
        self.add_finished()
        for action in ('remove', 'regenerate'):
            with self.subTest(action):
                self.add(action)
                with (patch.object(subtitle_regenerate.os, 'unlink', side_effect=PermissionError('fixture')),
                      self.assertLogs(level='WARNING') as logs):
                    self.worker.run_once()
                self.assertIn('fixture', logs.output[0])
                self.assertEqual(self.record()['request'], dict(action=action, reason='failed', waits_for=None))
                self.assertTrue(self.caption().exists())
                self.assertEqual(self.record()['actions'], ['remove', 'regenerate'])

    def test_a_renamed_video_that_is_not_scheduled_does_not_wait(self):
        self.add_finished()
        self.add('remove')
        with self.db:
            self.db.execute("UPDATE subtitle_jobs SET status='pending'")
            self.db.execute("UPDATE settings SET value='0' WHERE key='subtitle_backfill'")
        self.worker.run_once()
        self.assertEqual(self.record()['request']['reason'], 'not_finished')

    def test_a_caption_that_is_being_renamed_stays_owned(self):
        video = self.add_finished()
        for action in ('remove', 'restore'):  # Leaves a saved copy of the current caption.
            self.add(action)
            self.worker.run_once()
        self.add('remove')
        renamed = video.with_name('renamed.mkv')
        self.worker.moves = subtitle_moves.MoveLog(3600)
        for source, target in ((video, renamed), (self.caption(), self.root / 'renamed.en.srt')):
            source.rename(target)
            self.worker.moves.note(str(source), str(target))
        video.write_bytes(b'another video with the old name')
        self.assertEqual(self.record()['request']['waits_for'], 'worker')
        self.worker.run_once()
        self.assertEqual(self.rows(), [('1', 'remove', None)])
        self.add('cancel')
        self.assertEqual(self.add('remove'), 'caption_edited_or_missing')
        self.worker.moves.settle_seconds = 0
        self.worker.follow_moves()
        self.assertEqual(self.db.execute('SELECT caption_path FROM subtitle_outputs').fetchall(),
                         [(str(self.root / 'renamed.en.srt'),)])

    def rename_in_stash(self, source, target):
        """Stash can list the new path before the worker lets the subtitle follow."""
        source.rename(target)
        self.worker.moves = subtitle_moves.MoveLog(3600)
        self.worker.moves.note(str(source), str(target))
        with self.db:
            self.db.execute("UPDATE subtitle_jobs SET path=?, status='pending'", (str(target),))

    def check_restore_after_a_rename(self, *, expected):
        """The restore must wait until the current subtitle has followed the video."""
        with self.hold_jobs():
            self.worker.run_once()
        self.assertEqual(self.caption().read_bytes(), NEW)
        self.assertEqual(self.rows(), [('1', 'restore', None)])
        self.worker.moves.settle_seconds = 0
        self.worker.run_once()
        self.worker.run_once()
        self.assertEqual((self.root / 'renamed.en.srt').read_bytes(), expected)
        self.assertEqual(self.record()['actions'], ['remove', 'regenerate', 'restore'])

    def test_a_restore_requested_before_a_rename_keeps_a_copy(self):
        self.prepare_swap()
        self.assertIsNone(self.add('restore'))
        self.rename_in_stash(self.root / 'private-fixture-1.mkv', self.root / 'renamed.mkv')
        self.check_restore_after_a_rename(expected=OLD)

    def test_a_restore_requested_during_a_rename_keeps_the_current_subtitle(self):
        self.prepare_swap()
        self.rename_in_stash(self.root / 'private-fixture-1.mkv', self.root / 'renamed.mkv')
        self.assertIsNone(self.add('restore'))
        self.check_restore_after_a_rename(expected=NEW)

    def test_a_removal_waits_for_a_folder_renamed_in_stash(self):
        self.add_finished()
        self.add('remove')
        folder = self.root / 'folder'
        self.rename_in_stash(self.root / 'private-fixture-1.mkv', self.root / 'renamed.mkv')
        self.worker.moves = subtitle_moves.MoveLog(3600)
        self.worker.moves.note(str(self.root / 'old'), str(folder), directory=True)
        with self.db:
            self.db.execute('UPDATE subtitle_jobs SET path=?', (str(folder / 'video.mkv'),))
        with self.hold_jobs():
            self.worker.run_once()
        self.assertEqual(self.rows(), [('1', 'remove', None)])

    def test_a_restored_subtitle_that_is_not_published_yet_is_in_progress(self):
        self.add_finished()
        self.add('remove')
        self.worker.run_once()
        self.add('restore')
        with patch.object(self.worker, 'publish_staged'), self.hold_jobs():
            self.worker.run_once()
        self.assertEqual((self.record()['state'], self.record()['actions']), ('running', []))
        self.assertEqual(self.add('restore'), 'being_processed')
        self.worker.run_once()
        self.assertEqual((self.record()['state'], self.record()['actions']), ('finished', ['remove', 'regenerate']))
        self.assertEqual(self.caption().read_bytes(), OLD)

    def test_a_subtitle_in_another_language_does_not_block_a_restore(self):
        video = self.add_finished()
        with self.media.directory(self.root) as fd:
            other = subtitle_files.stage(self.db, self.media, fd, video, subtitle_files.signature(fd, video.name),
                                         b'fr', language='fr')
        self.assertTrue(subtitle_files.publish(self.db, self.media, other))
        (self.root / 'private-fixture-1.1080p.mkv').write_bytes(b'another version')
        self.add('remove')
        self.worker.run_once()
        self.assertEqual(self.record()['actions'], ['restore'])
        self.add('restore')
        self.worker.run_once()
        self.assertEqual(self.caption().read_bytes(), OLD)

    def test_a_subtitle_of_another_video_blocks_a_restore(self):
        self.add_finished()
        self.add('remove')
        self.worker.run_once()
        (self.root / 'private-fixture-1.en.mkv').write_bytes(b'another video')
        self.caption().write_bytes(b'its own subtitle')
        self.assertEqual(self.record()['actions'], [])
        self.assertEqual(self.add('restore'), 'other_caption_present')
        self.assertEqual(self.job()[4], 'caption_removed')

    def test_files_offer_nothing_when_changes_are_off(self):
        self.add_finished()
        record, = subtitle_status.files(self.db, self.media, ['1'])
        self.assertEqual((record['actions'], record['request']), ([], None))


if __name__ == '__main__':
    unittest.main()
