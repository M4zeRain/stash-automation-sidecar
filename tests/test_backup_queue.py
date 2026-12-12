from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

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
