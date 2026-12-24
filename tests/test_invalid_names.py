from contextlib import closing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from watchdog.events import DirCreatedEvent, DirDeletedEvent, DirMovedEvent, FileCreatedEvent, FileDeletedEvent

import automation
import subtitle_files
import subtitle_moves


BAD = os.fsdecode(b'bad-\xff')


class InvalidNameTests(unittest.TestCase):
    """Linux allows names that are not valid text. SQLite and JSON cannot hold them."""

    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.temp / 'media'
        self.folder = self.root / 'folder'
        self.folder.mkdir(parents=True)
        self.enterContext(patch.multiple(
            automation, DB_PATH=self.temp / 'state.db', ROOTS=(self.root,), SUBTITLES_ENABLED=True, APPLY=True,
            POLL=0, STABLE=0, changes={}, dir_changes={},
        ))
        self.db = self.enterContext(closing(automation.database()))
        self.moves = subtitle_moves.MoveLog(0)
        self.watcher = automation.Handler(moves=self.moves)

    def tasks(self, event):
        self.watcher.dispatch(event)
        for _ in range(3):
            automation.stable_events(self.db)
            automation.stable_directories(self.db)
        return self.db.execute('SELECT kind, target FROM tasks').fetchall()

    def test_a_video_is_scanned_through_its_folder(self):
        video = self.folder / f'{BAD}.mp4'
        video.write_bytes(b'fixture')
        self.assertEqual(self.tasks(FileCreatedEvent(str(video))), [('scan', str(self.folder))])

    def test_a_deleted_video_is_cleaned_through_its_folder(self):
        self.assertEqual(self.tasks(FileDeletedEvent(str(self.folder / f'{BAD}.mp4'))), [('clean', str(self.folder))])

    def test_a_folder_is_scanned_through_the_one_above_it(self):
        video = self.folder / BAD / BAD / 'video.mp4'
        video.parent.mkdir(parents=True)
        video.write_bytes(b'fixture')
        self.assertEqual(self.tasks(FileCreatedEvent(str(video))), [('scan', str(self.folder))])

    def test_a_new_folder_is_scanned_through_the_one_above_it(self):
        video = self.folder / BAD / 'video.mp4'
        video.parent.mkdir()
        video.write_bytes(b'fixture')
        os.utime(video, (1, 1))
        self.assertEqual(self.tasks(DirCreatedEvent(str(video.parent))), [('scan', str(self.folder))])

    def test_a_deleted_folder_is_cleaned_through_the_one_above_it(self):
        self.assertEqual(self.tasks(DirDeletedEvent(str(self.folder / BAD))), [('clean', str(self.folder))])

    def test_a_rename_while_stopped_to_such_a_name_is_not_followed(self):
        video = self.folder / 'video.mp4'
        video.write_bytes(b'fixture')
        media = subtitle_files.Media((self.root,), self.temp / 'ready')
        media.sentinel.touch()
        with media.directory(self.folder) as fd:
            output = subtitle_files.stage(self.db, media, fd, video, subtitle_files.signature(fd, video.name), b'caption')
        subtitle_files.publish(self.db, media, output)
        video.rename(self.folder / f'{BAD}.mp4')
        subtitle_moves.recover(self.db, media, self.moves)
        subtitle_moves.follow(self.db, media, self.moves)
        self.assertEqual(self.moves.found, {})

    def test_a_rename_to_such_a_name_is_not_followed(self):
        self.watcher.dispatch(DirMovedEvent(str(self.folder), str(self.root / BAD)))
        self.assertEqual(self.moves.snapshot(), ())
        self.watcher.dispatch(DirMovedEvent(str(self.root / BAD), str(self.folder)))
        self.assertEqual(len(self.moves.snapshot()), 1)


if __name__ == '__main__':
    unittest.main()
