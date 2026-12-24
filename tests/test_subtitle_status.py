from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
import unittest

import subtitle_files
import subtitle_queue
import subtitle_status


CAPTION = b'1\n00:00:00,100 --> 00:00:01,000\nA caption.\n'
NOW = 1_000_000


class SubtitleStatusTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / 'media'
        self.root.mkdir()
        self.sentinel = self.root / '.ready'
        self.sentinel.touch()
        self.media = subtitle_files.Media((self.root,), self.sentinel)
        self.db = self.enterContext(closing(sqlite3.connect(':memory:')))
        self.db.execute('CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        subtitle_queue.initialize(self.db)
        self.setting('subtitle_backfill', '1')

    def setting(self, key, value):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)', (key, value))

    def add(self, file_id, *, status='finished', imported=1, backfill=0, listed=1, name=None, **columns):
        video = self.root / (name or f'fixture-{file_id}.mkv')
        video.write_bytes(b'disposable media')
        values = dict(file_id=file_id, path=str(video), imported_at=imported, modified_at='fixture', size=16,
                      backfill=backfill, listed=listed, status=status, **columns)
        with self.db:
            self.db.execute(f"INSERT INTO subtitle_jobs({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                            tuple(values.values()))
        return video

    def publish(self, video, language='en'):
        with self.media.directory(self.root) as fd:
            output = subtitle_files.stage(self.db, self.media, fd, video, subtitle_files.signature(fd, video.name),
                                          CAPTION, language=language)
        self.assertTrue(subtitle_files.publish(self.db, self.media, output))
        return Path(output.caption_path)

    def caption_states(self, file_id='1'):
        record, = subtitle_status.files(self.db, self.media, [file_id])
        return [caption['state'] for caption in record['captions']]

    def test_older_videos_are_not_scheduled_while_backfill_is_off(self):
        self.add('1', status='pending', backfill=1)
        self.add('2', status='pending')
        self.setting('subtitle_backfill', '0')
        counts = subtitle_status.overview(self.db, NOW)['counts']
        self.assertEqual((counts['pending'], counts['not_scheduled']), (1, 1))
        self.assertEqual([job['file_id'] for job in
                          subtitle_status.jobs(self.db, 'not_scheduled', limit=10, offset=0)['jobs']], ['1'])
        self.assertEqual(subtitle_status.files(self.db, self.media, ['1'])[0]['state'], 'not_scheduled')
        self.setting('subtitle_backfill', '1')
        counts = subtitle_status.overview(self.db, NOW)['counts']
        self.assertEqual((counts['pending'], counts['not_scheduled']), (2, 0))

    def test_jobs_are_paged_newest_import_first(self):
        for file_id, imported in (('1', 10), ('2', 30), ('3', 20)):
            self.add(file_id, status='skipped', imported=imported, skip_reason='little_speech')
        self.add('4', status='skipped', listed=0, skip_reason='little_speech')
        page = subtitle_status.jobs(self.db, 'skipped', limit=2, offset=0)
        self.assertEqual((page['total'], [job['file_id'] for job in page['jobs']]), (3, ['2', '3']))
        self.assertEqual(page['jobs'][0]['skip_reason'], 'little_speech')
        page = subtitle_status.jobs(self.db, 'skipped', limit=2, offset=2)
        self.assertEqual((page['total'], [job['file_id'] for job in page['jobs']]), (3, ['1']))

    def test_job_fields_are_plain_values(self):
        self.add('1', status='pending', backfill=1, retry_at=NOW, attempts=2, last_error='busy', language='es',
                 name='a <b>"ž".mkv')
        self.assertEqual(subtitle_status.jobs(self.db, 'pending', limit=1, offset=0)['jobs'], [{
            'file_id': '1', 'path': str(self.root / 'a <b>"ž".mkv'), 'state': 'pending', 'origin': 'backfill',
            'attempts': 2, 'skip_reason': None, 'last_error': 'busy', 'language': 'es',
            'retry_at': '1970-01-12T13:46:40+00:00', 'caption_written_at': None, 'retry': False,
        }])

    def test_caption_date_comes_from_the_written_file(self):
        caption = self.publish(self.add('1'))
        written = datetime.fromtimestamp(int(caption.stat().st_mtime), timezone.utc).isoformat()
        record, = subtitle_status.files(self.db, self.media, ['1'])
        self.assertEqual(record['captions'], [{'language': 'en', 'written_at': written, 'state': 'present'}])
        self.assertEqual(record['caption_written_at'], written)
        self.assertEqual(subtitle_status.jobs(self.db, 'finished', limit=1, offset=0)['jobs'][0]['caption_written_at'],
                         written)

    def test_every_caption_of_a_file_is_listed(self):
        video = self.add('1')
        self.publish(video, 'es')
        self.publish(video)
        record, = subtitle_status.files(self.db, self.media, ['1'])
        self.assertEqual([caption['language'] for caption in record['captions']], ['en', 'es'])

    def test_captions_are_checked_on_disk(self):
        caption = self.publish(self.add('1'))
        self.assertEqual(self.caption_states(), ['present'])
        self.sentinel.unlink()
        self.assertEqual(self.caption_states(), ['unavailable'])
        self.sentinel.touch()
        caption.write_bytes(CAPTION + b'\n')
        self.assertEqual(self.caption_states(), ['changed_or_missing'])
        caption.unlink()
        self.assertEqual(self.caption_states(), ['changed_or_missing'])

    def test_saved_copies_are_reported(self):
        self.add('1')
        self.assertFalse(subtitle_status.files(self.db, self.media, ['1'])[0]['saved_copy'])
        with self.db:
            self.db.execute("INSERT INTO subtitle_saved VALUES ('1', 'digest', ?, 'identity')", (CAPTION,))
        self.assertTrue(subtitle_status.files(self.db, self.media, ['1'])[0]['saved_copy'])

    def test_current_job_and_pause(self):
        video = self.add('1', status='running', lease_until=NOW + 60)
        subtitle_queue.set_pause(self.db, 'all')
        overview = subtitle_status.overview(self.db, NOW)
        self.assertEqual(overview['current'], {'file_id': '1', 'path': str(video)})
        self.assertEqual((overview['pause'], overview['state'], overview['active']), ('all', 'draining', 1))
        self.assertIsNone(overview['hold_until'])

    def test_a_long_history_is_listed_quickly(self):
        with self.db:
            self.db.executemany("""
                INSERT INTO subtitle_jobs(file_id, path, imported_at, modified_at, size, backfill, status)
                VALUES (?, ?, ?, 'fixture', 16, 0, 'finished')
            """, ((str(number), f'/media/{number}.mkv', number) for number in range(5000)))
            self.db.executemany("""
                INSERT INTO subtitle_outputs(caption_path, video_path, signature, staging_name, device, inode, mtime,
                                             digest, published)
                VALUES (?, ?, '', '', '', '', '1000000000', '', 1)
            """, ((f'/media/{number}.en.srt', f'/media/{number}.mkv') for number in range(5000)))
        started = time.perf_counter()
        page = subtitle_status.jobs(self.db, 'finished', limit=50, offset=0)
        self.assertLess(time.perf_counter() - started, 0.5)
        self.assertEqual((page['total'], page['jobs'][0]['file_id']), (5000, '4999'))
        self.assertEqual({job['caption_written_at'] for job in page['jobs']}, {'1970-01-01T00:00:01+00:00'})

    def test_tables_from_an_older_release_count_as_missing(self):
        self.add('1')
        for change in ('DROP TABLE subtitle_saved', 'ALTER TABLE subtitle_outputs DROP COLUMN caption_language'):
            with self.subTest(change):
                self.db.execute(change)
                self.assertFalse(subtitle_status.overview(self.db, NOW)['initialized'])
                self.assertEqual(subtitle_status.files(self.db, self.media, ['1']),
                                 [{'file_id': '1', 'state': 'not_monitored'}])
                self.assertEqual(subtitle_status.jobs(self.db, 'finished', limit=1, offset=0)['total'], 0)
                self.assertTrue(subtitle_status.initialized(self.db))  # The command line still reports the queue.
                self.db.execute('CREATE TABLE IF NOT EXISTS subtitle_saved (file_id TEXT)')

    def test_unknown_files_and_missing_tables(self):
        self.add('1', listed=0)
        unknown = [{'file_id': '1', 'state': 'not_monitored'}, {'file_id': '2', 'state': 'not_monitored'}]
        self.assertEqual(subtitle_status.files(self.db, self.media, ['1', '2']), unknown)
        with closing(sqlite3.connect(':memory:')) as empty:
            empty.execute('CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            overview = subtitle_status.overview(empty, NOW)
            self.assertFalse(overview['initialized'])
            self.assertEqual(set(overview['counts'].values()), {0})
            self.assertEqual(set(overview['counts']), set(subtitle_status.STATES))
            self.assertEqual(subtitle_status.jobs(empty, 'finished', limit=1, offset=0), {'total': 0, 'retryable': 0, 'jobs': []})
            self.assertEqual(subtitle_status.files(empty, self.media, ['1', '2']), unknown)


if __name__ == '__main__':
    unittest.main()
