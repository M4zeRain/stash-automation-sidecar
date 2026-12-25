from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

import automation
import subgen_client
import subtitle_files
import subtitle_maintenance
import subtitle_queue
import subtitle_regenerate
import subtitle_speech
import subtitle_worker


OLD = b'1\n00:00:00,100 --> 00:00:01,000\nThe old caption.\n'
NEW = b'1\n00:00:00,100 --> 00:00:01,000\nThe new caption.\n'


class CaptionFixture(unittest.TestCase):
    """A queue with published captions, shared with the request tests."""

    def setUp(self):
        # The real detector is only installed on x86_64. These tests supply their own measurements.
        detector = patch.object(subtitle_speech, 'detector')
        detector.start()
        self.addCleanup(detector.stop)
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.temp / 'media'
        self.root.mkdir()
        self.sentinel = self.root / '.ready'
        self.sentinel.touch()
        self.db_path = self.temp / 'state.db'
        self.enterContext(patch.multiple(automation, DB_PATH=self.db_path, ROOTS=(self.root,),
                                         MEDIA_SENTINEL=self.sentinel, SUBTITLES_ENABLED=True, APPLY=True))
        self.db = self.enterContext(closing(automation.database()))
        self.media = subtitle_files.Media((self.root,), self.sentinel)
        with self.db:
            self.db.execute("INSERT INTO settings(key, value) VALUES ('subtitle_backfill', '1')")
        subtitle_queue.set_pause(self.db, 'all')
        config = subtitle_worker.Config('http://subgen.test', '', self.temp / 'meminfo', self.temp / 'pressure',
                                        15, 8, 2, 30, 600, 0, 'off')
        admission = Mock()
        admission.deferred.return_value = None
        self.subgen = Mock()
        self.subgen.detect.return_value = 'en'
        self.subgen.english.return_value = NEW
        self.worker = subtitle_worker.Worker(self.db, self.media, config, admission, self.subgen, Event(),
                                             stable_seconds=0, cleanup_grace=300)

    def add_finished(self, file_id='1', *, status='finished', listed=1, publish=True, content=b'disposable media'):
        video = self.root / f'private-fixture-{file_id}.mkv'
        if not video.exists():
            video.write_bytes(content)
        with self.media.directory(self.root) as fd:
            signature = subtitle_files.signature(fd, video.name)
            if publish:
                output = subtitle_files.stage(self.db, self.media, fd, video, signature, OLD)
        if publish:
            self.assertTrue(subtitle_files.publish(self.db, self.media, output))
        with self.db:
            self.db.execute('''
                INSERT INTO subtitle_jobs(file_id, path, imported_at, modified_at, size, backfill, listed, status,
                                          attempts, language, signature, stable_since)
                VALUES (?, ?, 1, 'fixture', 16, 1, ?, ?, 2, 'nn', ?, 2)
            ''', (file_id, str(video), listed, status, signature))
        return video

    def caption(self, file_id='1'):
        return self.root / f'private-fixture-{file_id}.en.srt'

    def job(self, file_id='1'):
        return self.db.execute('SELECT status, attempts, language, last_error, skip_reason FROM subtitle_jobs '
                               'WHERE file_id=?', (file_id,)).fetchone()

    def cli(self, *args):
        output = StringIO()
        with redirect_stdout(output):
            subtitle_maintenance.main(list(args), db_path=self.db_path)
        return output.getvalue()

    def regenerate(self, *args, file_id='1'):
        return self.cli('regenerate', '--file-id', file_id, *args)

    def restore(self, *args, file_id='1'):
        return self.cli('restore-caption', '--file-id', file_id, *args)

    def backups(self):
        return list(self.temp.glob('*.subtitle-backup-*.db'))

    def replace_caption(self, payload):
        """Publish a new generated caption in place of the removed one, as the worker would."""
        video = self.root / 'private-fixture-1.mkv'
        with self.media.directory(self.root) as fd:
            output = subtitle_files.stage(self.db, self.media, fd, video,
                                          subtitle_files.signature(fd, video.name), payload)
        self.assertTrue(subtitle_files.publish(self.db, self.media, output))
        with self.db:
            self.db.execute("UPDATE subtitle_jobs SET status='finished', language='en' WHERE file_id='1'")


class RegenerateTests(CaptionFixture):
    def test_preview_changes_nothing_and_hides_paths(self):
        self.add_finished()
        output = self.regenerate()
        self.assertIn('file_id=1 eligible', output)
        self.assertNotIn('private-fixture', output)
        self.assertEqual(self.caption().read_bytes(), OLD)
        self.assertEqual(self.job(), ('finished', 2, 'nn', None, None))
        self.assertFalse(self.backups())

    def test_apply_backs_up_then_resets_only_the_selected_job(self):
        self.add_finished('1')
        self.add_finished('2')
        output = self.regenerate('--apply')
        self.assertIn('file_id=1 queued', output)
        self.assertFalse(self.caption('1').exists())
        self.assertEqual(self.caption('2').read_bytes(), OLD)
        self.assertEqual(self.job('1'), ('pending', 0, None, None, None))
        self.assertEqual(self.job('2'), ('finished', 2, 'nn', None, None))
        self.assertEqual(self.db.execute('SELECT video_path FROM subtitle_outputs').fetchall(),
                         [(str(self.root / 'private-fixture-2.mkv'),)])
        backup, = self.backups()
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        with closing(sqlite3.connect(backup)) as snapshot:
            self.assertEqual(snapshot.execute("SELECT status FROM subtitle_jobs WHERE file_id='1'").fetchone(),
                             ('finished',))

    def test_apply_requires_a_quiet_queue(self):
        self.add_finished('1')
        self.add_finished('2')
        subtitle_queue.set_pause(self.db, 'none')
        for command in (self.regenerate, self.restore):
            with self.assertRaisesRegex(SystemExit, 'Pause all'):
                command('--apply')
        subtitle_queue.set_pause(self.db, 'all')
        with self.db:
            self.db.execute("UPDATE subtitle_jobs SET status='running' WHERE file_id='2'")
        with self.assertRaisesRegex(SystemExit, 'running subtitle claims'):
            self.regenerate('--apply')
        with self.db:
            self.db.execute("UPDATE subtitle_jobs SET status='finished' WHERE file_id='2'")
            self.db.execute("UPDATE subtitle_outputs SET published=0 WHERE video_path LIKE '%-2.mkv'")
        with self.assertRaisesRegex(SystemExit, 'staged subtitle outputs'):
            self.regenerate('--apply')
        self.assertEqual(self.caption().read_bytes(), OLD)
        self.assertFalse(self.backups())

    def assert_refused(self, reason):
        before = {path.name: path.read_bytes() for path in self.root.iterdir()}
        job = self.job()
        self.assertIn(f'file_id=1 {reason}', self.regenerate())
        self.assertIn(f'file_id=1 {reason}', self.regenerate('--apply'))
        self.assertEqual({path.name: path.read_bytes() for path in self.root.iterdir()}, before)
        self.assertEqual(self.job(), job)
        self.assertFalse(self.backups())

    def test_apply_stops_if_work_resumes_during_the_command(self):
        self.add_finished()
        original = subtitle_regenerate.save

        def save(db, *args):
            original(db, *args)
            subtitle_queue.set_pause(db, 'none')

        with patch.object(subtitle_regenerate, 'save', save), self.assertRaisesRegex(SystemExit, 'Pause all'):
            self.regenerate('--apply')
        self.assertEqual((self.caption().read_bytes(), self.job()[0]), (OLD, 'finished'))

    def test_apply_works_on_the_queue_of_an_older_release(self):
        """The sidecar adds new tables only while subtitles are on."""
        for command, result in ((self.regenerate, 'queued'), (self.restore, 'staged')):
            with self.subTest(result):
                if result == 'queued':
                    self.add_finished()
                with self.db:
                    self.db.execute('DROP TABLE subtitle_requests')
                self.assertIn(f'file_id=1 {result}', command('--apply'))

    def test_edited_caption_is_never_touched(self):
        self.add_finished()
        self.caption().write_bytes(OLD + b'\n2\n00:00:02,000 --> 00:00:03,000\nMy edit.\n')
        self.assert_refused('caption_edited_or_missing')

    def test_replaced_caption_is_never_touched(self):
        self.add_finished()
        self.caption().unlink()
        self.caption().write_bytes(OLD)
        self.assert_refused('caption_edited_or_missing')

    def test_external_caption_is_never_touched(self):
        self.add_finished(publish=False)
        self.caption().write_bytes(OLD)
        self.assert_refused('no_generated_caption')

    def test_other_caption_would_stop_a_new_one(self):
        self.add_finished()
        (self.root / 'private-fixture-1.fr.srt').write_bytes(OLD)
        self.assert_refused('other_caption_present')

    def test_caption_policy_allows_an_unrelated_language(self):
        self.add_finished()
        (self.root / 'private-fixture-1.fr.srt').write_bytes(OLD)
        with patch.dict('os.environ', {'AUTOMATION_SUBTITLE_EXTRACT_EMBEDDED': '1'}):
            self.assertIn('file_id=1 eligible', self.regenerate())
            (self.root / 'private-fixture-1.eng.srt').write_bytes(OLD)
            self.assert_refused('other_caption_present')

    def test_shared_video_name_is_refused(self):
        self.add_finished()
        (self.root / 'private-fixture-1.mp4').write_bytes(b'second video')
        self.assert_refused('other_caption_present')

    def test_unfinished_unlisted_and_missing_files_are_refused(self):
        self.assertIn('file_id=9 not_listed', self.regenerate(file_id='9'))
        video = self.add_finished(status='failed')
        self.assert_refused('not_finished')
        with self.db:
            self.db.execute("UPDATE subtitle_jobs SET status='finished', listed=0")
        self.assert_refused('not_listed')
        with self.db:
            self.db.execute('UPDATE subtitle_jobs SET listed=1')
            self.db.execute("UPDATE settings SET value='0' WHERE key='subtitle_backfill'")
        self.assert_refused('backfill_disabled')
        with self.db:
            self.db.execute("UPDATE settings SET value='1' WHERE key='subtitle_backfill'")
        video.unlink()
        self.assert_refused('media_unavailable')

    def test_saved_copy_survives_a_failure_while_removing_the_caption(self):
        self.add_finished()
        with patch.object(subtitle_regenerate.os, 'unlink', side_effect=OSError('fixture failure')):
            self.assertIn('file_id=1 media_unavailable', self.regenerate('--apply'))
        self.assertEqual(self.caption().read_bytes(), OLD)
        self.assertEqual(self.job()[0], 'finished')
        self.assertEqual(self.db.execute('SELECT payload FROM subtitle_saved').fetchall(), [(OLD,)])
        self.assertIn('file_id=1 eligible', self.regenerate())

    def test_restore_after_a_failed_attempt(self):
        self.add_finished()
        self.regenerate('--apply')
        with self.db:
            self.db.execute("UPDATE subtitle_jobs SET status='skipped', skip_reason='no_usable_subtitle_cues', "
                            "last_error='none' WHERE file_id='1'")
        self.assertIn('file_id=1 eligible', self.restore())
        self.assertFalse(self.caption().exists())
        self.assertIn('file_id=1 staged', self.restore('--apply'))
        self.worker.run_once()
        self.assertEqual(self.caption().read_bytes(), OLD)
        self.assertEqual(self.job(), ('finished', 0, None, None, None))
        self.assertIn('file_id=1 eligible', self.regenerate())

    def test_restoring_twice_swaps_the_captions(self):
        self.add_finished()
        self.regenerate('--apply')
        self.replace_caption(NEW)
        for expected in (OLD, NEW, OLD):
            self.assertIn('file_id=1 staged', self.restore('--apply'))
            self.worker.run_once()
            self.assertEqual(self.caption().read_bytes(), expected)

    def assert_restore_refused(self, reason):
        before = {path.name: path.read_bytes() for path in self.root.iterdir()}
        self.assertIn(f'file_id=1 {reason}', self.restore('--apply'))
        self.worker.run_once()
        self.assertEqual({path.name: path.read_bytes() for path in self.root.iterdir()}, before)

    def test_restore_refuses_to_replace_an_edited_or_external_caption(self):
        self.add_finished()
        self.assert_restore_refused('no_saved_caption')
        self.regenerate('--apply')
        self.caption().write_bytes(b'external')
        self.assert_restore_refused('other_caption_present')
        self.caption().unlink()
        self.replace_caption(NEW)
        self.caption().write_bytes(NEW + b'edited')
        self.assert_restore_refused('other_caption_present')

    def test_restore_refuses_a_different_video(self):
        video = self.add_finished()
        self.regenerate('--apply')
        video.write_bytes(b'a replacement video')
        self.assert_restore_refused('video_changed')

    def test_interrupted_restore_can_be_repeated(self):
        self.add_finished()
        self.regenerate('--apply')
        self.replace_caption(NEW)
        with patch.object(subtitle_files, 'insert_staged', side_effect=OSError('fixture failure')):
            self.assertIn('file_id=1 media_unavailable', self.restore('--apply'))
        self.assertIn('file_id=1 staged', self.restore('--apply'))
        self.worker.run_once()
        self.assertEqual(self.caption().read_bytes(), OLD)

    def test_restore_handles_several_files(self):
        for file_id in ('1', '2'):
            self.add_finished(file_id)
        self.cli('regenerate', '--file-id', '1', '--file-id', '2', '--apply')
        output = self.cli('restore-caption', '--file-id', '1', '--file-id', '2', '--apply')
        self.assertIn('file_id=1 staged', output)
        self.assertIn('file_id=2 staged', output)
        self.worker.run_once()
        self.assertEqual([self.caption(file_id).read_bytes() for file_id in ('1', '2')], [OLD, OLD])

    def remove(self, *args):
        return self.cli('remove-caption', *args)

    def with_speech(self, longest):
        """Report the given longest speech stretch for each video, in seconds."""
        def measure(media, video, max_duration):
            return dict(duration_seconds=60, speech_seconds=1, confident_seconds=0,
                        longest_seconds=longest[video.stem.rpartition('-')[2]])
        return patch.object(subtitle_speech, 'measure_video', side_effect=measure)

    def test_remove_by_file_id_saves_the_caption_and_rescans(self):
        self.add_finished('1')
        self.add_finished('2')
        self.assertIn('file_id=1 eligible', self.remove('--file-id', '1'))
        self.assertTrue(self.caption('1').exists())
        self.assertIn('file_id=1 removed', self.remove('--file-id', '1', '--apply'))
        self.assertFalse(self.caption('1').exists())
        self.assertTrue(self.caption('2').exists())
        self.assertEqual(self.job('1'), ('skipped', 2, 'nn', None, 'caption_removed'))
        self.assertEqual(self.db.execute('SELECT kind, target, status FROM tasks').fetchall(),
                         [('caption_scan', str(self.root), 'pending')])
        self.assertEqual(len(self.backups()), 1)
        self.assertIn('file_id=1 staged', self.restore('--apply'))
        self.worker.run_once()
        self.assertEqual(self.caption('1').read_bytes(), OLD)
        self.assertEqual(self.job('1')[0], 'finished')

    def test_remove_never_touches_an_edited_caption(self):
        self.add_finished()
        self.caption().write_bytes(OLD + b'edit')
        self.assertIn('file_id=1 caption_edited_or_missing', self.remove('--file-id', '1', '--apply'))
        self.assertEqual(self.caption().read_bytes(), OLD + b'edit')
        self.assertEqual(self.job()[0], 'finished')
        self.assertFalse(self.backups())

    def test_remove_little_speech_measures_each_video_once(self):
        for file_id in '1234':
            self.add_finished(file_id)
        self.add_finished('5', status='failed')
        with self.db:
            self.db.execute("UPDATE subtitle_jobs SET language=NULL WHERE file_id='4'")
        with self.with_speech({'1': 0.4, '2': 0.5, '3': 0, '4': 0}) as measure:
            preview = self.remove('--little-speech')
            self.assertEqual(measure.call_count, 3)
            measure.reset_mock()
            applied = self.remove('--little-speech', '--apply')
            self.assertEqual(measure.call_count, 3)
        for file_id, result in (('1', 'eligible'), ('2', 'has_speech'), ('3', 'eligible'), ('4', 'not_transcribed')):
            self.assertIn(f'file_id={file_id} {result}', preview)
            self.assertIn(f'file_id={file_id} {result}'.replace('eligible', 'removed'), applied)
        self.assertNotIn('file_id=5', preview)
        self.assertEqual([self.caption(file_id).exists() for file_id in '1234'], [False, True, False, True])
        self.assertEqual(self.job('1')[4], 'little_speech')

    def test_remove_little_speech_keeps_a_caption_it_cannot_measure(self):
        self.add_finished()
        with patch.object(subtitle_speech, 'measure_video', side_effect=subgen_client.SubgenError('fixture')):
            self.assertIn('file_id=1 not_measured', self.remove('--little-speech', '--apply'))
        self.assertTrue(self.caption().exists())

    def test_remove_little_speech_needs_a_cutoff_and_a_selection(self):
        self.add_finished()
        with patch.dict('os.environ', {'AUTOMATION_SUBTITLE_MIN_SPEECH_SECONDS': '0'}):
            with self.assertRaisesRegex(SystemExit, 'AUTOMATION_SUBTITLE_MIN_SPEECH_SECONDS'):
                self.remove('--little-speech')
        with self.assertRaises(SystemExit), patch('sys.stderr', StringIO()):
            self.remove('--apply')
        subtitle_queue.set_pause(self.db, 'none')
        with self.assertRaisesRegex(SystemExit, 'Pause all'):
            self.remove('--file-id', '1', '--apply')

    def test_worker_detects_the_language_again_and_writes_a_new_caption(self):
        if not (shutil.which('ffmpeg') and shutil.which('ffprobe')):
            self.skipTest('the development environment does not have FFmpeg')
        video = self.root / 'private-fixture-1.mkv'
        subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', 'color=size=32x32:duration=2',
                        '-f', 'lavfi', '-i', 'sine=frequency=880:duration=2', '-c:v', 'mpeg4', '-c:a', 'aac',
                        str(video)], check=True, capture_output=True, timeout=15)
        self.add_finished()
        content = video.read_bytes()
        self.regenerate('--apply')
        self.worker.run_once()
        self.assertFalse(self.caption().exists())
        subtitle_queue.set_pause(self.db, 'none')
        self.worker.run_once()
        self.subgen.detect.assert_called_once()
        self.assertEqual(self.subgen.english.call_args.args[1], 'en')
        self.assertIn(b'The new caption.', self.caption().read_bytes())
        self.assertEqual(self.job()[:3], ('finished', 1, 'en'))
        self.assertEqual(video.read_bytes(), content)


if __name__ == '__main__':
    unittest.main()
