from contextlib import closing, contextmanager
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import requests

import automation


class BackupQueueTests(unittest.TestCase):
    def test_missing_scene_file_does_not_block_backup(self):
        with TemporaryDirectory() as directory:
            temp = Path(directory)
            with (
                patch.object(automation, "DB_PATH", temp / "state.db"),
                patch.object(automation, "APPLY", True),
                patch.object(automation, "gql") as gql,
                closing(automation.database()) as db,
            ):
                gql.side_effect = [
                    {"jobQueue": []},
                    {"backupDatabase": str(temp / "mock-backup.zip")},
                ]
                db.execute(
                    "INSERT INTO scenes (id, path, first_seen, status) VALUES (?, ?, ?, ?)",
                    ("scene-1", str(temp / "missing.mp4"), "2000-01-01T00:00:00Z", "pending"),
                )
                automation.queue(db, "generate", "scene-1")
                automation.queue(db, "backup", "database")

                automation.advance(db)

                statuses = dict(db.execute("SELECT kind, status FROM tasks"))
                self.assertEqual(statuses["generate"], "pending")
                self.assertEqual(statuses["backup"], "finished")
                gql.assert_called_with(
                    automation.BACKUP,
                    {"input": {"download": False, "includeBlobs": False}},
                )


class FailedBackupTests(unittest.TestCase):
    """A failed backup can leave a full copy of the database beside the live one, so tries must be few."""

    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.backup_error = RuntimeError('Stash GraphQL error: moving database backup failed')
        self.sent = []

    def gql(self, query, variables=None):
        if query == automation.JOBS:
            return {'jobQueue': []}
        if query == automation.BACKUP:
            self.sent.append('backup')
            if self.backup_error:
                raise self.backup_error
            return {'backupDatabase': None}
        if query == automation.CLEAN_METADATA:
            self.sent.append('clean')
            return {'metadataClean': '7'}
        if query == automation.JOB:
            return {'findJob': {'status': 'FINISHED'}}
        raise AssertionError(query)

    @contextmanager
    def sidecar(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / 'media'
            root.mkdir()
            sentinel = root / '.stash-automation-volume-ok'
            sentinel.touch()
            with (
                patch.object(automation, 'DB_PATH', Path(directory) / 'state.db'),
                patch.object(automation, 'ROOTS', (root,)),
                patch.object(automation, 'MEDIA_SENTINEL', sentinel),
                patch.object(automation, 'APPLY', True),
                patch.object(automation, 'CLEAN_MODE', 'apply'),
                patch.object(automation, 'CLEAN_DELAY', 0),
                patch.object(automation, 'gql', self.gql),
                closing(automation.database()) as db,
            ):
                self.root = str(root)
                yield db

    def pass_time(self, db, seconds):
        db.execute('UPDATE tasks SET updated_at=updated_at-?', (seconds,))
        db.commit()

    def backup(self, db):
        return db.execute("SELECT status, attempts FROM tasks WHERE kind='backup'").fetchone()

    def test_failed_backup_lets_other_tasks_run(self):
        with self.sidecar() as db:
            automation.queue(db, 'backup', 'database')
            automation.queue(db, 'clean', self.root)
            for _ in range(3):
                automation.advance(db)
            self.assertEqual(self.sent, ['backup', 'clean'])

    def test_failed_backup_is_tried_three_times_with_growing_waits(self):
        with self.sidecar() as db:
            automation.queue(db, 'backup', 'database')
            for wait, tries in ((0, 1), (14 * 60, 1), (2 * 60, 2), (59 * 60, 2), (2 * 60, 3), (86400, 3)):
                self.pass_time(db, wait)
                automation.advance(db)
                self.assertEqual(len(self.sent), tries)
            self.assertEqual(self.backup(db), ('failed', 3))

    def test_next_scheduled_backup_starts_afresh(self):
        with self.sidecar() as db:
            automation.queue(db, 'backup', 'database')
            for _ in range(3):
                automation.advance(db)
                self.pass_time(db, 3601)
            self.backup_error = None
            automation.queue(db, 'backup', 'database')
            automation.advance(db)
            self.assertEqual(self.backup(db), ('finished', 1))

    def test_unanswered_backup_is_not_repeated(self):
        """Stash may still be writing it."""
        self.backup_error = requests.ReadTimeout('timed out')
        with self.sidecar() as db:
            automation.queue(db, 'backup', 'database')
            automation.advance(db)
            self.pass_time(db, 86400)
            automation.advance(db)
            self.assertEqual(self.sent, ['backup'])
            self.assertEqual(self.backup(db), ('failed', 1))

    def test_log_says_what_to_check(self):
        logging.disable(logging.NOTSET)
        with self.sidecar() as db, self.assertLogs('stash-automation', 'ERROR') as logs:
            automation.queue(db, 'backup', 'database')
            automation.advance(db)
        self.assertIn('moving database backup failed', logs.output[0])
        self.assertIn('backup directory', logs.output[0])
        self.assertIn('15 minutes', logs.output[0])
