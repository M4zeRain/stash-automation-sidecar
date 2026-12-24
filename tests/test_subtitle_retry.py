from contextlib import closing
import sqlite3
import unittest

import subtitle_queue
import subtitle_retry
import subtitle_status


ALL_SKIPS = (
    'little_speech', 'no_speech', 'no_audio', 'no_usable_subtitle_cues', 'caption_removed', 'existing_external_caption',
    'existing_embedded_caption', 'caption_already_exists', 'ambiguous_embedded_caption', 'ambiguous_video_basename',
    'preferred_language_unavailable',
)


class SubtitleRetryTests(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(':memory:')))
        self.db.execute('CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        subtitle_queue.initialize(self.db)
        self.backfill('1')

    def backfill(self, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('subtitle_backfill', ?)", (value,))

    def add(self, file_id, status='failed', **columns):
        values = dict(dict(file_id=file_id, path=f'/media/{file_id}.mkv', imported_at=1, modified_at='fixture', size=16,
                           backfill=0, status=status, attempts=4, retry_at=9e9, last_error='busy'), **columns)
        with self.db:
            self.db.execute(f"INSERT INTO subtitle_jobs({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                            tuple(values.values()))

    def states(self):
        return dict(self.db.execute('SELECT file_id, status FROM subtitle_jobs'))

    def offered(self, state):
        answer = subtitle_status.jobs(self.db, state, limit=100, offset=0, manage=True)
        chosen = [job['file_id'] for job in answer['jobs'] if job['retry']]
        self.assertEqual(answer['retryable'], len(chosen))
        return chosen

    def test_a_failed_video_starts_over(self):
        self.add('1')
        self.assertIsNone(subtitle_retry.retry(self.db, '1'))
        self.assertEqual(self.db.execute('SELECT status, attempts, retry_at, last_error FROM subtitle_jobs').fetchone(),
                         ('pending', 0, 0, None))
        self.assertEqual(subtitle_queue.claim(self.db, now=10, lease_seconds=5).file_id, '1')
        self.assertEqual(subtitle_retry.retry(self.db, '1'), 'nothing_to_retry')
        self.assertEqual(self.states(), {'1': 'running'})

    def test_only_reasons_that_can_change_are_offered_and_accepted(self):
        for reason in ALL_SKIPS:
            self.add(reason, 'skipped', skip_reason=reason)
        self.add('old', 'skipped')
        expected = set(ALL_SKIPS[5:])
        self.assertEqual(set(self.offered('skipped')), expected)
        accepted = {reason for reason in (*ALL_SKIPS, 'old') if subtitle_retry.retry(self.db, reason) is None}
        self.assertEqual(accepted, expected)
        self.assertEqual({name for name, status in self.states().items() if status == 'pending'}, expected)

    def test_every_failed_video_and_nothing_else(self):
        for number in range(3):
            self.add(str(number))
        self.add('skipped', 'skipped', skip_reason='existing_external_caption')
        self.add('finished', 'finished')
        self.add('running', 'running')
        self.add('unlisted', listed=0)
        self.assertEqual(self.offered('failed'), ['0', '1', '2'])
        self.assertEqual(subtitle_retry.retry_failed(self.db), 3)
        self.assertEqual(self.states(), {'0': 'pending', '1': 'pending', '2': 'pending', 'skipped': 'skipped',
                                         'finished': 'finished', 'running': 'running', 'unlisted': 'failed'})
        self.assertEqual(subtitle_retry.retry_failed(self.db), 0)

    def test_refusals_have_a_reason(self):
        self.add('1', listed=0)
        self.add('2', backfill=1)
        self.add('3')
        self.add('4', 'finished')
        self.backfill('0')
        with self.db:
            self.db.execute("INSERT INTO subtitle_requests(file_id, action, requested_at) VALUES ('3', 'restore', 1)")
        for file_id, reason in (('0', 'not_listed'), ('1', 'not_listed'), ('2', 'backfill_disabled'),
                                ('3', 'request_waiting'), ('4', 'nothing_to_retry')):
            with self.subTest(file_id):
                self.assertEqual(subtitle_retry.retry(self.db, file_id), reason)
        self.assertEqual(self.offered('failed'), [])
        self.assertEqual(subtitle_retry.retry_failed(self.db), 0)

    def test_a_request_that_ended_does_not_block_a_retry(self):
        self.add('1')
        with self.db:
            self.db.execute("""
                INSERT INTO subtitle_requests(file_id, action, requested_at, finished_at, result)
                VALUES ('1', 'restore', 1, 2, 'failed')
            """)
        self.assertIsNone(subtitle_retry.retry(self.db, '1'))

    def test_a_retry_waits_while_work_is_paused(self):
        self.add('1')
        subtitle_queue.set_pause(self.db, 'all')
        self.assertIsNone(subtitle_retry.retry(self.db, '1'))
        self.assertIsNone(subtitle_queue.claim(self.db, now=10, lease_seconds=5))
        subtitle_queue.set_pause(self.db, 'none')
        self.assertEqual(subtitle_queue.claim(self.db, now=10, lease_seconds=5).file_id, '1')

    def test_nothing_is_offered_when_changes_are_off(self):
        self.add('1')
        answer = subtitle_status.jobs(self.db, 'failed', limit=10, offset=0)
        self.assertEqual((answer['retryable'], answer['jobs'][0]['retry']), (0, False))


if __name__ == '__main__':
    unittest.main()
