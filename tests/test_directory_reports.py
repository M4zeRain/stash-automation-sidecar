from contextlib import closing
from pathlib import Path
import sqlite3
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from watchdog.events import DirCreatedEvent, DirDeletedEvent, FileCreatedEvent, FileDeletedEvent, FileMovedEvent

import automation
import directory_cleanup
import directory_reports
from subtitle_files import Media


class DirectoryReportsTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.temp / 'media'
        self.root.mkdir()
        self.sentinel = self.temp / 'volume-ok'
        self.sentinel.touch()
        self.db_path = self.temp / 'state.db'
        self.db = self.enterContext(closing(sqlite3.connect(self.db_path)))
        directory_reports.initialize(self.db)
        self.reports = directory_reports.DirectoryReports(
            Media((self.root,), self.sentinel), automation.EXTENSIONS, 120,
        )
        self.enterContext(patch.object(automation, 'ROOTS', (self.root,)))
        self.watcher = automation.Handler(self.reports)
        self.folder = self.root / 'downloads'
        self.folder.mkdir()

    def findings(self):
        return dict(self.db.execute("SELECT path, finding FROM directory_reports"))

    def settle(self):
        with patch.object(directory_reports.time, 'monotonic', return_value=10**12):
            self.reports.settle(self.db)

    def test_empty_directory_is_debounced_and_later_invalidated(self):
        self.watcher.dispatch(DirCreatedEvent(str(self.folder)))
        self.reports.settle(self.db)
        self.assertEqual(self.findings(), {})
        self.settle()
        self.assertEqual(self.findings(), {str(self.folder): 'empty'})
        with closing(sqlite3.connect(self.db_path)) as reopened:
            self.assertEqual(reopened.execute("SELECT finding FROM directory_reports").fetchone(), ('empty',))
        download = self.folder / 'video.part'
        download.touch()
        self.watcher.dispatch(FileCreatedEvent(str(download)))
        self.settle()
        self.assertEqual(self.findings(), {})

    def test_move_within_library_reports_only_the_source_leftovers(self):
        target = self.root / 'target'
        target.mkdir()
        moved = target / 'video.mp4'
        moved.touch()
        remaining = self.folder / 'info.txt'
        remaining.write_text('keep this')
        self.watcher.dispatch(FileMovedEvent(str(self.folder / moved.name), str(moved)))
        self.settle()
        self.assertEqual(self.findings(), {str(self.folder): 'leftovers'})
        self.assertEqual(remaining.read_text(), 'keep this')

    def test_unavailable_volume_holds_observation_until_restored(self):
        media_path = self.folder / 'video.mp4'
        (self.folder / 'cover.txt').touch()
        self.watcher.dispatch(FileDeletedEvent(str(media_path)))
        self.sentinel.unlink()
        self.settle()
        self.assertEqual(self.findings(), {})
        self.sentinel.touch()
        self.settle()
        self.assertEqual(self.findings(), {str(self.folder): 'leftovers'})

    def test_removed_tree_clears_nested_observations(self):
        nested = self.folder / 'nested'
        nested.mkdir()
        self.watcher.dispatch(DirCreatedEvent(str(nested)))
        self.settle()
        self.assertEqual(self.findings(), {str(nested): 'empty'})
        nested.rmdir()
        self.folder.rmdir()
        self.watcher.dispatch(DirDeletedEvent(str(self.folder)))
        self.settle()
        self.assertEqual(self.findings(), {})

    def test_audit_finds_existing_empties_without_writing_reports(self):
        nested = self.folder / 'nested'
        nested.mkdir()
        outside = self.temp / 'outside'
        outside.mkdir()
        (self.folder / 'link').symlink_to(outside, target_is_directory=True)
        other_root = self.root / 'other'
        other_root.mkdir()
        media = Media((self.root, other_root), self.sentinel)
        self.assertEqual(list(directory_reports.audit_empty(media)), [nested])
        self.assertEqual(self.findings(), {})

    def test_audit_requires_the_media_sentinel(self):
        self.sentinel.unlink()
        with self.assertRaisesRegex(OSError, 'sentinel'):
            list(directory_reports.audit_empty(self.reports.media))

    def test_preview_requires_both_old_report_and_unchanged_empty_directory(self):
        new = self.root / 'new'
        occupied = self.root / 'occupied'
        recently_changed = self.root / 'recent'
        for folder in (new, occupied, recently_changed):
            folder.mkdir()
        (occupied / '.partial').touch()
        cutoff = self.folder.stat().st_ctime
        old = cutoff - 10
        with self.db:
            self.db.executemany("INSERT INTO directory_reports VALUES (?, 'empty', ?)", (
                (str(self.folder), old), (str(new), cutoff + 10), (str(occupied), old),
                (str(recently_changed), old), (str(self.root), old),
            ))
        current = directory_reports.os.fstat

        def metadata(fd):
            info = current(fd)
            if info.st_ino == recently_changed.stat().st_ino:
                return Mock(st_dev=info.st_dev, st_mtime=cutoff + 10, st_ctime=cutoff + 10)
            return info

        with patch.object(directory_reports.os, 'fstat', side_effect=metadata):
            found = list(directory_reports.preview_cleanup(
                self.db, self.reports.media, now=cutoff + 6, grace_seconds=5,
            ))
        self.assertEqual(found, [(self.folder, old)])
        self.assertTrue(self.folder.is_dir())
        self.assertTrue((occupied / '.partial').is_file())
        self.assertEqual(len(self.findings()), 5)

    def test_preview_refuses_unavailable_media(self):
        self.sentinel.unlink()
        with self.assertRaisesRegex(OSError, 'sentinel'):
            list(directory_reports.preview_cleanup(self.db, self.reports.media, now=100, grace_seconds=10))

    def clean_due(self, *, now):
        directory_cleanup.clean_due(
            self.db, self.reports.media, self.reports.remove_empty, now=now, grace=3600,
        )

    def test_cleanup_removes_only_empty_directories_observed_after_media_removal(self):
        new = self.root / 'new'
        new.mkdir()
        occupied = self.root / 'occupied'
        occupied.mkdir()
        (occupied / '.partial').touch()
        self.watcher.dispatch(DirCreatedEvent(str(new)))
        self.watcher.dispatch(FileDeletedEvent(str(self.folder / 'finished.mp4')))
        self.watcher.dispatch(FileDeletedEvent(str(occupied / 'finished.mp4')))
        self.settle()
        now = time.time()
        self.clean_due(now=now + 10)
        self.assertTrue(self.folder.exists())
        self.clean_due(now=now + 3601)
        self.assertFalse(self.folder.exists())
        self.assertTrue(new.is_dir())
        self.assertTrue((occupied / '.partial').is_file())
        self.assertNotIn(str(self.folder), self.findings())
        self.assertEqual(list(directory_cleanup.history(self.db)), [
            dict(path=str(self.folder), removed_at=now + 3601),
        ])
        with patch.object(automation, 'note_directory') as note:
            self.watcher.dispatch(DirDeletedEvent(str(self.folder)))
            note.assert_not_called()

    def test_cleanup_keeps_replaced_directory_and_holds_when_volume_is_unavailable(self):
        self.watcher.dispatch(FileDeletedEvent(str(self.folder / 'old.mp4')))
        self.settle()
        self.sentinel.unlink()
        self.clean_due(now=time.time() + 7200)
        self.assertTrue(self.folder.exists())
        self.sentinel.touch()
        self.folder.rename(self.root / 'original')
        self.folder.mkdir()
        self.clean_due(now=time.time() + 7200)
        self.assertTrue(self.folder.exists())
        self.assertTrue((self.root / 'original').is_dir())

    def test_cleanup_uses_atomic_empty_removal_when_contents_appear(self):
        self.watcher.dispatch(FileDeletedEvent(str(self.folder / 'old.mp4')))
        self.settle()
        rmdir = directory_cleanup.os.rmdir

        def late_file(name, *, dir_fd):
            (self.folder / 'late-download').touch()
            return rmdir(name, dir_fd=dir_fd)

        with patch.object(directory_cleanup.os, 'rmdir', side_effect=late_file):
            self.clean_due(now=time.time() + 7200)
        self.assertTrue((self.folder / 'late-download').exists())
        self.assertIn(str(self.folder), self.findings())
        self.assertEqual(list(directory_cleanup.history(self.db)), [])

    def test_cleanup_queue_reports_when_candidates_can_be_checked(self):
        observations = (
            ('ready', 'empty', 60, 0), ('grace', 'empty', 95, 0),
            ('retry', 'empty', 60, 120), ('leftover', 'leftovers', 60, 0),
        )
        with self.db:
            for name, finding, observed_at, retry_at in observations:
                path = str(self.root / name)
                self.db.execute('INSERT INTO directory_reports VALUES (?,?,?)', (path, finding, observed_at))
                self.db.execute('INSERT INTO directory_cleanup_candidates VALUES (?,?,?,?,?,?)',
                                (path, '1', '2', '3', '4', retry_at))
        with closing(sqlite3.connect(self.db_path.as_uri() + '?mode=ro', uri=True)) as reader:
            records = list(directory_cleanup.queue_status(reader, now=100, grace=10))
        self.assertEqual([(Path(row['path']).name, row['state'], row['next_check_at']) for row in records], [
            ('ready', 'ready_for_check', 70), ('grace', 'waiting_for_grace', 105),
            ('retry', 'waiting_for_retry', 120),
        ])
        self.assertEqual(len(self.findings()), len(observations))

    def test_cleanup_history_is_bounded_and_survives_reopen(self):
        with patch.object(directory_cleanup, 'HISTORY_LIMIT', 2), self.db:
            for number in range(3):
                directory_cleanup.record_removal(self.db, str(self.root / str(number)), 100 + number)
        with closing(sqlite3.connect(self.db_path.as_uri() + '?mode=ro', uri=True)) as reader:
            records = list(directory_cleanup.history(reader))
        self.assertEqual(records, [
            dict(path=str(self.root / '2'), removed_at=102),
            dict(path=str(self.root / '1'), removed_at=101),
        ])

    def test_cleanup_rejects_replacement_before_the_removal_event_settles(self):
        for notify_replacement in (False, True):
            with self.subTest(notify_replacement=notify_replacement):
                folder = self.root / str(notify_replacement)
                folder.mkdir()
                departed = folder / 'old.mp4'
                departed.touch()
                departed.unlink()
                if not notify_replacement:
                    self.watcher.dispatch(FileDeletedEvent(str(departed)))
                folder.rename(self.root / f'original-{notify_replacement}')
                folder.mkdir()
                if notify_replacement:
                    # Inotify can have queued the file event before the folder was replaced.
                    self.watcher.dispatch(FileDeletedEvent(str(departed)))
                    self.watcher.dispatch(DirCreatedEvent(str(folder)))
                self.settle()
                self.clean_due(now=time.time() + 7200)
                self.assertTrue(folder.is_dir())
                self.assertEqual(self.findings()[str(folder)], 'empty')
                self.assertEqual(list(directory_cleanup.history(self.db)), [])

    def test_synthetic_move_cannot_schedule_removal_of_a_new_folder(self):
        target = self.root / 'moved'
        target.mkdir()
        (target / 'old.mp4').touch()
        self.watcher.dispatch(DirCreatedEvent(str(self.folder)))
        self.watcher.dispatch(FileMovedEvent(
            str(self.folder / 'old.mp4'), str(target / 'old.mp4'), is_synthetic=True,
        ))
        self.settle()
        self.clean_due(now=time.time() + 7200)
        self.assertTrue(self.folder.is_dir())
        self.assertEqual(self.findings(), {str(self.folder): 'empty'})
