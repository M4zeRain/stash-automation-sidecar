from contextlib import closing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import automation


class FakeStash:
    """Answers the sidecar's requests, and forgets its jobs when it restarts."""

    def __init__(self):
        self.scenes = {}
        self.jobs = {}
        self.sent = []
        self.identify = {'sources': ['source'], 'options': {}}

    def restart(self):
        self.jobs.clear()

    def __call__(self, query, variables=None):
        if query == automation.JOBS:
            return {'jobQueue': []}
        if query == automation.JOB:
            status = self.jobs.get(variables['input']['id'])
            return {'findJob': status and {'status': status}}
        if query == automation.FILE_HASHES:
            phash = self.scenes.get(variables['id'])
            if phash is None:
                return {'findScene': None}
            return {'findScene': {'files': [{'fingerprints': [{'type': 'phash'}] if phash else []}]}}
        if query == automation.SCAN_CONFIG:
            return {'configuration': {'defaults': {'scan': {}}}}
        if query == automation.IDENTIFY_CONFIG:
            return {'configuration': {'defaults': {'identify': self.identify}}}
        names = {
            automation.SCAN: 'metadataScan', automation.GENERATE: 'metadataGenerate',
            automation.IDENTIFY: 'metadataIdentify', automation.CLEAN_METADATA: 'metadataClean',
            automation.OPTIMIZE: 'optimiseDatabase',
        }
        job = str(len(self.sent) + 1)
        self.sent.append(names[query])
        self.jobs[job] = 'FINISHED'
        return {names[query]: job}


class StashTaskTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        temp = Path(temporary.name)
        self.root = temp / 'media'
        self.root.mkdir()
        (self.root / '.ready').touch()
        self.stash = FakeStash()
        for name, value in {
            'DB_PATH': temp / 'state.db', 'ROOTS': (self.root,), 'MEDIA_SENTINEL': self.root / '.ready',
            'APPLY': True, 'CLEAN_MODE': 'apply', 'CLEAN_DELAY': 0, 'gql': self.stash,
        }.items():
            patcher = patch.object(automation, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        stack = closing(automation.database())
        self.db = stack.__enter__()
        self.addCleanup(stack.__exit__, None, None, None)

    def scene(self, scene_id, *, phash=False, on_disk=True):
        path = self.root / f'{scene_id}.mp4'
        if on_disk:
            path.write_bytes(b'video')
            os.utime(path, (1, 1))
        self.stash.scenes[scene_id] = phash
        self.db.execute("INSERT INTO scenes(id,path,first_seen,status) VALUES(?,?,'2000-01-01','pending')",
                        (scene_id, str(path)))
        self.db.commit()

    def cycle(self, times=1):
        for _ in range(times):
            automation.queue_new_scenes(self.db)
            automation.advance(self.db)

    def status(self, kind, target):
        return self.db.execute('SELECT status FROM tasks WHERE kind=? AND target=?', (kind, target)).fetchone()[0]

    def scene_status(self, scene_id):
        return self.db.execute('SELECT status FROM scenes WHERE id=?', (scene_id,)).fetchone()[0]

    def test_missing_video_does_not_block_other_scenes_or_cleanup(self):
        self.scene('1', on_disk=False)
        self.scene('2', phash=True)
        automation.queue(self.db, 'clean', str(self.root))
        self.cycle(6)
        self.assertEqual(self.scene_status('2'), 'attempted')
        self.assertEqual(self.status('clean', str(self.root)), 'finished')
        self.assertEqual(self.scene_status('1'), 'pending')

    def test_waiting_cleanup_does_not_block_other_work(self):
        automation.queue(self.db, 'clean', str(self.root))
        automation.queue(self.db, 'optimize', 'database')
        with patch.object(automation, 'CLEAN_DELAY', 300):
            self.cycle(2)
        self.assertEqual(self.stash.sent, ['optimiseDatabase'])
        self.assertEqual(self.status('clean', str(self.root)), 'pending')

    def test_scene_that_left_stash_is_not_queued_again(self):
        self.scene('1', on_disk=False)
        self.cycle()
        del self.stash.scenes['1']
        self.cycle(2)
        self.assertEqual(self.scene_status('1'), 'removed')
        self.assertEqual(self.status('generate', '1'), 'finished')
        self.assertEqual(self.stash.sent, [])

    def test_scan_and_cleanup_resume_after_stash_restarts(self):
        for kind, mutation in (('scan', 'metadataScan'), ('clean', 'metadataClean')):
            with self.subTest(kind=kind):
                self.stash.sent.clear()
                automation.queue(self.db, kind, str(self.root))
                self.cycle()
                self.stash.restart()
                self.cycle(2)
                self.assertEqual(self.stash.sent, [mutation] * 2)
                self.assertEqual(self.status(kind, str(self.root)), 'finished')

    def test_new_scene_is_identified_after_stash_restarts(self):
        self.scene('1', phash=True)
        self.cycle()
        self.stash.restart()
        self.cycle(2)
        self.assertEqual(self.stash.sent, ['metadataIdentify'] * 2)
        self.assertEqual(self.scene_status('1'), 'attempted')

    def test_scene_that_keeps_losing_its_job_is_given_up(self):
        self.scene('1')
        self.scene('2', phash=True)
        for _ in range(20):
            self.cycle()
            self.stash.restart()
        self.assertEqual(self.stash.sent.count('metadataGenerate'), 4)
        self.assertEqual(self.stash.sent.count('metadataIdentify'), 4)
        self.assertEqual((self.scene_status('1'), self.scene_status('2')), ('phash_missing', 'attempted'))

    def end_jobs(self, status):
        self.stash.jobs = dict.fromkeys(self.stash.jobs, status)

    def test_cancelled_scene_job_is_not_submitted_again(self):
        self.scene('1')
        self.scene('2', phash=True)
        for _ in range(12):
            self.cycle()
            self.end_jobs('CANCELLED')
        self.assertEqual(sorted(self.stash.sent), ['metadataGenerate', 'metadataIdentify'])
        self.assertEqual((self.scene_status('1'), self.scene_status('2')), ('phash_missing', 'attempted'))
        self.assertEqual((self.status('generate', '1'), self.status('identify', '2')), ('cancelled', 'cancelled'))

    def test_failing_scene_job_stops_after_four_submissions(self):
        self.scene('1')
        self.scene('2', phash=True)
        for _ in range(20):
            self.cycle()
            self.end_jobs('FAILED')
        self.assertEqual(self.stash.sent.count('metadataGenerate'), 4)
        self.assertEqual(self.stash.sent.count('metadataIdentify'), 4)
        self.assertEqual((self.scene_status('1'), self.scene_status('2')), ('phash_missing', 'attempted'))

    def test_scene_job_that_fails_once_still_completes(self):
        self.scene('1', phash=True)
        self.cycle()
        self.end_jobs('FAILED')
        self.cycle(2)
        self.assertEqual(self.stash.sent, ['metadataIdentify'] * 2)
        self.assertEqual(self.status('identify', '1'), 'finished')

    def test_cancelled_scan_runs_again_after_the_next_change(self):
        automation.queue(self.db, 'scan', str(self.root))
        self.cycle()
        self.end_jobs('CANCELLED')
        self.cycle(3)
        self.assertEqual(self.stash.sent, ['metadataScan'])
        automation.queue(self.db, 'scan', str(self.root))
        self.cycle(2)
        self.assertEqual(self.stash.sent, ['metadataScan'] * 2)

    def test_lost_maintenance_waits_for_its_next_turn(self):
        automation.queue(self.db, 'optimize', 'database')
        self.cycle()
        self.stash.restart()
        self.cycle(2)
        self.assertEqual(self.stash.sent, ['optimiseDatabase'])
        automation.queue(self.db, 'optimize', 'database')
        self.cycle(2)
        self.assertEqual(self.stash.sent, ['optimiseDatabase'] * 2)

    def test_tasks_stuck_by_an_earlier_version_are_released(self):
        self.db.executemany(
            "INSERT INTO tasks(kind,target,status,job_id,attempts,updated_at) VALUES(?,?,'unknown','7',1,1)",
            [('scan', str(self.root)), ('optimize', 'database')])
        self.db.commit()
        automation.release_lost_tasks(self.db)
        self.assertEqual(self.status('scan', str(self.root)), 'pending')
        self.assertEqual(self.status('optimize', 'database'), 'failed')

    def test_scenes_wait_for_identify_settings_without_holding_up_other_work(self):
        self.scene('1', phash=True)
        automation.queue(self.db, 'identify', '1')
        automation.queue(self.db, 'optimize', 'database')
        for nothing_saved in (None, {'sources': [], 'options': None}):
            self.stash.identify = nothing_saved
            with patch.object(automation, 'identify_warned', False):
                with self.assertLogs('stash-automation', 'WARNING') as logs:
                    for _ in range(3):
                        automation.advance(self.db)
            self.assertEqual(len([line for line in logs.output if 'Identify' in line]), 1)
        self.assertEqual(self.stash.sent, ['optimiseDatabase'])
        self.stash.identify = {'sources': ['source'], 'options': {}}
        automation.advance(self.db)
        self.assertEqual(self.stash.sent, ['optimiseDatabase', 'metadataIdentify'])


if __name__ == '__main__':
    unittest.main()
