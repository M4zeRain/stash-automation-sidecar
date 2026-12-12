from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import automation


class PortableConfigTests(unittest.TestCase):
    def test_media_roots_are_scoped_absolute_directories(self):
        self.assertEqual(automation.parse_media_roots('/library/one:/library/two'),
                         (Path('/library/one'), Path('/library/two')))
        for value in ('/', 'relative', '/library/../elsewhere', '/library:'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                automation.parse_media_roots(value)

    def test_schedule_rejects_unknown_actions_and_unsafe_overrides(self):
        backup = {'name': 'backup', 'job': 'backup', 'at': '02:00'}
        for entries in ([backup, backup], [{**backup, 'job': 'unknown'}], [{**backup, 'at': '24:00'}],
                        [{**backup, 'weekdays': [True]}], [{**backup, 'target': '/'}]):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                automation.parse_maintenance_schedule(json.dumps(entries))

    def test_configured_schedule_remembers_the_due_date_across_midnight(self):
        entries = [{'name': 'backup', 'job': 'backup', 'at': '23:50', 'weekdays': [6]}]
        schedule = automation.parse_maintenance_schedule(json.dumps(entries))
        monday = datetime.fromisoformat('2000-01-03T00:10:00+00:00')
        with (
            TemporaryDirectory() as temp,
            patch.multiple(automation, DB_PATH=Path(temp) / 'state.db', APPLY=True, MAINTENANCE=True,
                           MAINTENANCE_SCHEDULE=schedule),
            patch.object(automation, 'datetime', wraps=datetime) as clock,
            closing(automation.database()) as db,
        ):
            clock.now.return_value = monday
            automation.schedule_maintenance(db)
            automation.schedule_maintenance(db)
            self.assertEqual(db.execute('SELECT kind, target FROM tasks').fetchall(), [('backup', 'database')])
            self.assertEqual(db.execute("SELECT key FROM settings WHERE key LIKE 'maintenance:%'").fetchall(),
                             [('maintenance:backup:2000-01-02',)])
