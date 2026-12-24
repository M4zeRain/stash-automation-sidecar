from contextlib import closing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch

from watchdog.events import DirMovedEvent, FileMovedEvent
from watchdog.observers import Observer

import automation
import subtitle_files
import subtitle_moves
import subtitle_queue
import subtitle_worker


SRT = b'1\n00:00:00,100 --> 00:00:01,000\nA test caption.\n'


class SubtitleMoveTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.temp / 'media'
        self.folder = self.root / 'import'
        self.folder.mkdir(parents=True)
        self.sentinel = self.root / '.ready'
        self.sentinel.touch()
        self.enterContext(patch.multiple(
            automation, DB_PATH=self.temp / 'state.db', ROOTS=(self.root,), MEDIA_SENTINEL=self.sentinel,
            SUBTITLES_ENABLED=True, APPLY=True,
        ))
        self.db = self.enterContext(closing(automation.database()))
        self.media = subtitle_files.Media((self.root,), self.sentinel)
        self.moves = subtitle_moves.MoveLog(0)
        self.watcher = automation.Handler(moves=self.moves)
        self.admission = Mock()
        self.admission.deferred.return_value = None
        self.subgen = Mock()
        self.on_caption_removed = Mock()
        config = subtitle_worker.Config('http://subgen.test', '', self.temp / 'meminfo', self.temp / 'pressure',
                                        15, 8, 2, 30, 600, 0, 'srt')
        self.worker = subtitle_worker.Worker(
            self.db, self.media, config, self.admission, self.subgen, Event(), stable_seconds=0,
            cleanup_grace=300, on_caption_removed=self.on_caption_removed, moves=self.moves,
        )
        self.video = self.folder / 'old.mp4'
        self.caption = self.folder / 'old.en.srt'
        self.publish(self.video)

    def publish(self, video, content=b'fixture video'):
        video.write_bytes(content)
        with self.media.directory(video.parent) as fd:
            output = subtitle_files.stage(self.db, self.media, fd, video,
                                          subtitle_files.signature(fd, video.name), SRT)
        self.assertTrue(subtitle_files.publish(self.db, self.media, output))
        with self.db:
            self.db.execute('UPDATE subtitle_outputs SET scan_pending=0')

    def move(self, source, target):
        event = DirMovedEvent if source.is_dir() else FileMovedEvent
        source.rename(target)
        self.watcher.dispatch(event(str(source), str(target)))

    def tracked(self):
        return dict(self.db.execute('SELECT video_path, caption_path FROM subtitle_outputs'))

    def pass_time(self, *moments):
        for moment in moments:
            with patch.object(subtitle_worker, 'time') as clock:
                clock.time.return_value = moment
                self.worker.maintain_outputs()

    def test_caption_renamed_with_its_video_stays_owned(self):
        for captions_first in (False, True):
            with self.subTest(captions_first=captions_first):
                new = self.folder / f'new-{captions_first}.mp4'
                pairs = [(self.video, new), (self.caption, new.with_suffix('.en.srt'))]
                for source, target in reversed(pairs) if captions_first else pairs:
                    self.move(source, target)
                self.worker.run_once()
                self.assertEqual(self.tracked(), {str(new): str(new.with_suffix('.en.srt'))})
                self.assertEqual(self.db.execute('SELECT scan_pending FROM subtitle_outputs').fetchone(), (1,))
                self.video, self.caption = new, new.with_suffix('.en.srt')

    def test_followed_caption_is_still_cleaned_up_after_its_video_is_deleted(self):
        new = self.folder / 'new.mp4'
        self.move(self.video, new)
        self.move(self.caption, self.folder / 'new.en.srt')
        self.worker.run_once()
        new.unlink()
        self.pass_time(10**10, 10**10 + 300)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_moved_directory_keeps_caption_ownership(self):
        target = self.root / 'renamed'
        self.move(self.folder, target)
        self.worker.run_once()
        self.assertEqual(self.tracked(), {str(target / 'old.mp4'): str(target / 'old.en.srt')})

    def test_file_and_directory_moves_are_followed_in_order(self):
        self.move(self.folder, self.root / 'renamed')
        self.move(self.root / 'renamed' / 'old.mp4', self.root / 'renamed' / 'new.mp4')
        self.move(self.root / 'renamed', self.root / 'final')
        self.worker.run_once()
        self.assertEqual(self.tracked(), {str(self.root / 'final/new.mp4'): str(self.root / 'final/new.en.srt')})

    def test_leftover_caption_follows_a_video_renamed_alone(self):
        self.move(self.video, self.folder / 'new.mp4')
        self.worker.run_once()
        self.assertEqual({path.name for path in self.folder.iterdir()}, {'new.mp4', 'new.en.srt'})
        self.assertEqual((self.folder / 'new.en.srt').read_bytes(), SRT)
        self.assertEqual(self.tracked(), {str(self.folder / 'new.mp4'): str(self.folder / 'new.en.srt')})
        self.on_caption_removed.assert_not_called()

    def test_caption_leaving_a_folder_hands_the_folder_to_directory_cleanup(self):
        target = self.root / 'elsewhere'
        target.mkdir()
        self.move(self.video, target / 'old.mp4')
        self.worker.run_once()
        self.assertTrue((target / 'old.en.srt').is_file())
        self.assertEqual(self.on_caption_removed.call_args.args[0], self.folder)

    def test_renamed_video_does_not_repeat_inference(self):
        new = self.folder / 'new.mp4'
        self.move(self.video, new)
        file = {'id': '1', 'path': str(new), 'created_at': '2000-01-10T00:00:00Z',
                'mod_time': '2000-01-10T00:00:00Z', 'size': new.stat().st_size}
        subtitle_queue.discover(self.db, [{'files': [file]}], (self.root,), now=time.time(), backfill=True)
        self.worker.run_once()
        self.assertEqual(self.db.execute('SELECT status, skip_reason FROM subtitle_jobs').fetchone(),
                         ('finished', None))
        self.subgen.detect.assert_not_called()

    def test_edited_caption_is_neither_moved_nor_adopted(self):
        for renamed in (False, True):
            with self.subTest(renamed=renamed):
                folder = self.root / f'edited-{renamed}'
                folder.mkdir()
                self.publish(folder / 'old.mp4')
                caption = folder / 'old.en.srt'
                caption.write_bytes(b'edited by owner')
                self.move(folder / 'old.mp4', folder / 'new.mp4')
                if renamed:
                    self.move(caption, folder / 'new.en.srt')
                    caption = folder / 'new.en.srt'
                self.worker.run_once()
                self.pass_time(10**10, 10**10 + 300, 10**10 + 600)
                self.assertEqual(caption.read_bytes(), b'edited by owner')
                self.assertNotIn(str(folder / 'new.mp4'), self.tracked())

    def test_existing_caption_at_the_new_name_is_never_replaced(self):
        existing = self.folder / 'new.en.srt'
        existing.write_bytes(b'user caption')
        self.move(self.video, self.folder / 'new.mp4')
        self.worker.run_once()
        self.assertEqual(existing.read_bytes(), b'user caption')
        self.assertTrue(self.caption.exists())

    def test_caption_follows_when_the_video_name_is_shortened(self):
        """The old caption name can look like a caption of the new video name."""
        single = self.folder / 'single.1080p.mp4'
        self.publish(single, b'third fixture')
        self.move(single, self.folder / 'single.mp4')
        self.worker.run_once()
        self.assertEqual((self.folder / 'single.en.srt').read_bytes(), SRT)
        self.assertFalse((self.folder / 'single.1080p.en.srt').exists())

    def test_caption_with_a_language_follows_beside_a_similar_video(self):
        """A restored caption has a recorded language."""
        with self.db:
            self.db.execute("UPDATE subtitle_outputs SET caption_language='en'")
        similar = self.folder / 'old.1080p.mp4'
        similar.write_bytes(b'another version')
        self.move(similar, self.folder / 'new.1080p.mp4')
        self.move(self.video, self.folder / 'new.mp4')
        self.worker.run_once()
        self.assertEqual(self.tracked(), {str(self.folder / 'new.mp4'): str(self.folder / 'new.en.srt')})

    def test_caption_stays_when_another_video_takes_the_old_name(self):
        self.move(self.video, self.folder / 'original.mp4')
        self.video.write_bytes(b'replacement encode')
        self.worker.run_once()
        self.assertEqual(self.caption.read_bytes(), SRT)
        self.assertFalse((self.folder / 'original.en.srt').exists())

    def test_swapped_videos_never_claim_or_lose_the_other_caption(self):
        other = self.folder / 'other.mp4'
        self.publish(other, b'another fixture')
        spare = self.folder / 'spare.mp4'
        for source, target in ((self.video, spare), (other, self.video), (spare, other)):
            self.move(source, target)
            self.move(source.with_suffix('.en.srt'), target.with_suffix('.en.srt'))
        self.worker.run_once()
        self.assertTrue(self.tracked())
        for video, caption in self.tracked().items():
            self.assertEqual(caption, str(Path(video).with_suffix('.en.srt')))
            with self.media.directory(self.folder) as fd:
                self.assertTrue(self.worker.has_owned_output(
                    Path(video), fd, subtitle_files.signature(fd, Path(video).name)))
        self.assertTrue(self.caption.exists())
        self.assertTrue(other.with_suffix('.en.srt').exists())

    def captions(self):
        return {path.name: path.read_bytes() for path in self.root.rglob('*.srt')}

    def test_captions_follow_videos_renamed_in_a_chain(self):
        """Episode 2 becomes 3, then 1 becomes 2, in either order of their records."""
        for first, second in (('a', 'b'), ('z', 'y')):
            with self.subTest(first=first):
                one, two, three = (self.folder / f'{name}.mp4' for name in (first, second, f'{second}-last'))
                self.publish(one, first.encode())
                self.publish(two, second.encode())
                wanted = self.tracked()[str(two)], self.tracked()[str(one)]
                inodes = [Path(path).stat().st_ino for path in wanted]
                self.move(two, three)
                self.move(one, two)
                self.worker.run_once()
                followed = [video.with_suffix('.en.srt') for video in (three, two)]
                self.assertEqual([path.stat().st_ino for path in followed], inodes)
                self.assertEqual([self.tracked()[str(video)] for video in (three, two)], [str(p) for p in followed])
                self.assertFalse(one.with_suffix('.en.srt').exists())

    def test_caption_follows_when_a_video_without_one_takes_the_name(self):
        other = self.folder / 'other.mp4'
        other.write_bytes(b'another fixture')
        self.move(self.video, self.folder / 'new.mp4')
        self.move(other, self.video)
        self.worker.run_once()
        self.assertEqual(self.tracked(), {str(self.folder / 'new.mp4'): str(self.folder / 'new.en.srt')})
        self.assertFalse(self.caption.exists())

    def restart(self):
        self.moves = subtitle_moves.MoveLog(0)
        self.watcher = automation.Handler(moves=self.moves)
        self.worker = subtitle_worker.Worker(
            self.db, self.media, self.worker.config, self.admission, self.subgen, Event(), stable_seconds=0,
            cleanup_grace=300, on_caption_removed=self.on_caption_removed, moves=self.moves,
        )

    def test_caption_follows_a_rename_the_sidecar_missed(self):
        target = self.root / 'elsewhere'
        target.mkdir()
        self.video.rename(target / 'new.mp4')
        with self.db:
            self.db.execute('UPDATE subtitle_outputs SET missing_since=1')
        self.restart()
        self.worker.run_once()
        self.assertEqual(self.tracked(), {str(target / 'new.mp4'): str(target / 'new.en.srt')})
        self.assertEqual(self.captions(), {'new.en.srt': SRT})

    def test_a_found_video_waits_for_its_caption(self):
        """Its job can be due before the caption has moved, and would write a new one in its place."""
        new = self.folder / 'new.mp4'
        self.video.rename(new)
        scenes = [{'files': [{'id': '1', 'path': str(new), 'created_at': '1970-01-01T00:00:01+00:00',
                              'mod_time': 'fixture', 'size': new.stat().st_size}]}]
        subtitle_queue.discover(self.db, scenes, (self.root,), now=time.time(), backfill=True)
        self.restart()
        self.moves.settle_seconds = 60
        job = 'SELECT status, attempts, last_error FROM subtitle_jobs'
        with patch('subgen_client.probe_media', side_effect=AssertionError('The job ran too early.')):
            self.worker.run_once()
            self.assertEqual(self.db.execute(job).fetchone(), ('pending', 0, "waiting for the video's earlier caption"))
            self.moves.settle_seconds = 0
            with self.db:
                self.db.execute('UPDATE subtitle_jobs SET retry_at=0')
            self.worker.run_once()
        self.assertEqual(self.db.execute(job).fetchone()[0], 'finished')
        self.assertEqual(self.captions(), {'new.en.srt': SRT})

    def test_caption_in_a_folder_renamed_while_stopped_is_found(self):
        target = self.root / 'renamed'
        self.folder.rename(target)
        (target / 'old.mp4').rename(target / 'new.mp4')
        self.restart()
        self.worker.run_once()
        self.assertEqual(self.tracked(), {str(target / 'new.mp4'): str(target / 'new.en.srt')})
        self.assertEqual(self.captions(), {'new.en.srt': SRT})

    def test_a_chain_renamed_while_stopped_is_followed(self):
        two, three = self.folder / 'two.mp4', self.folder / 'three.mp4'
        self.publish(two, b'second fixture')
        inodes = [path.with_suffix('.en.srt').stat().st_ino for path in (two, self.video)]
        two.rename(three)
        self.video.rename(two)
        self.restart()
        self.worker.run_once()
        self.assertEqual([path.with_suffix('.en.srt').stat().st_ino for path in (three, two)], inodes)

    def test_a_missed_rename_and_a_later_one_take_over_a_name(self):
        """The search must not be replayed together with renames that the watcher reported."""
        two, three = self.folder / 'two.mp4', self.folder / 'three.mp4'
        self.publish(two, b'second fixture')
        inodes = [path.with_suffix('.en.srt').stat().st_ino for path in (two, self.video)]
        two.rename(three)
        self.restart()
        self.move(self.video, two)
        self.worker.run_once()
        self.assertEqual([path.with_suffix('.en.srt').stat().st_ino for path in (three, two)], inodes)
        self.assertEqual(self.tracked(), {str(path): str(path.with_suffix('.en.srt')) for path in (three, two)})

    def test_videos_swapped_while_stopped_keep_every_caption(self):
        other = self.folder / 'other.mp4'
        self.publish(other, b'another fixture')
        self.video.rename(self.folder / 'spare')
        other.rename(self.video)
        (self.folder / 'spare').rename(other)
        self.restart()
        self.worker.run_once()
        self.pass_time(10**10, 10**10 + 300, 10**10 + 600)
        self.assertEqual(len(self.captions()), 2)

    def test_a_rename_during_the_search_is_followed_to_its_end(self):
        found, final = self.folder / 'found.mp4', self.folder / 'final.mp4'
        self.video.rename(found)
        self.restart()
        original = subtitle_moves.search

        def search(roots):
            result = original(roots)
            self.move(found, final)
            return result

        with patch.object(subtitle_moves, 'search', search):
            self.worker.recover_moves()
        self.worker.run_once()
        self.assertEqual(self.tracked(), {str(final): str(final.with_suffix('.en.srt'))})

    def test_the_search_waits_for_the_media_and_needs_one_match(self):
        self.video.rename(self.folder / 'new.mp4')
        os.link(self.folder / 'new.mp4', self.folder / 'copy.mp4')
        self.restart()
        self.sentinel.unlink()
        self.worker.run_once()
        self.sentinel.touch()
        self.worker.run_once()
        self.assertEqual(self.tracked(), {str(self.video): str(self.caption)})
        (self.folder / 'copy.mp4').unlink()
        self.sentinel.unlink()
        self.worker.run_once()
        self.sentinel.touch()
        self.worker.run_once()
        self.assertEqual(self.tracked(), {str(self.folder / 'new.mp4'): str(self.folder / 'new.en.srt')})

    def test_the_library_is_not_searched_without_a_missing_video(self):
        self.restart()
        with patch.object(subtitle_moves, 'search', side_effect=AssertionError):
            self.worker.run_once()

    def test_cleanup_waits_for_moves_to_settle(self):
        self.moves.settle_seconds = 120
        self.move(self.video, self.folder / 'new.mp4')
        self.worker.run_once()
        self.pass_time(10**10, 10**10 + 300)
        self.assertTrue(self.caption.exists())
        self.moves.settle_seconds = 0
        self.worker.run_once()
        self.assertTrue((self.folder / 'new.en.srt').exists())

    def test_unavailable_media_keeps_the_move_until_restored(self):
        self.move(self.video, self.folder / 'new.mp4')
        self.sentinel.unlink()
        self.worker.follow_moves()
        self.worker.run_once()
        self.sentinel.touch()
        self.worker.run_once()
        self.assertTrue((self.folder / 'new.en.srt').exists())

    def test_missing_caption_needs_a_second_check_before_its_record_is_dropped(self):
        # Cleanup can look just before the watcher delivers a rename.
        self.caption.unlink()
        self.pass_time(10**10)
        self.assertEqual(len(self.tracked()), 1)
        self.pass_time(10**10 + 61)
        self.assertEqual(self.tracked(), {})

    def test_settled_moves_are_forgotten(self):
        self.move(self.video, self.folder / 'new.mp4')
        self.worker.run_once()
        self.assertFalse(self.moves.affects(str(self.video)))

    def test_real_watcher_events_follow_file_and_directory_renames(self):
        observer = Observer()
        observer.schedule(self.watcher, str(self.root), recursive=True)
        observer.start()
        try:
            self.video.rename(self.folder / 'new.mp4')
            self.caption.rename(self.folder / 'new.en.srt')
            self.folder.rename(self.root / 'renamed')
            target = self.root / 'renamed' / 'new.mp4'
            deadline = time.monotonic() + 10
            while str(target) not in self.tracked() and time.monotonic() < deadline:
                time.sleep(0.1)
                self.worker.follow_moves()
        finally:
            observer.stop()
            observer.join()
        self.assertEqual(self.tracked(), {str(target): str(target.with_suffix('.en.srt'))})


if __name__ == '__main__':
    unittest.main()
