from contextlib import closing
import http.client
import json
from pathlib import Path
import socket
import sqlite3
import struct
import threading
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import automation
import directory_reports
import folder_review
import healthcheck
import status_api
import subtitle_files
import subtitle_queue


KEY = 'fixture-key'
INFO = dict(version='4.9', mode='apply', subtitles_enabled=True, manage=True, caption_policy=None)


class StatusApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        self.db_path = self.temp / 'state.db'
        self.key_path = self.temp / 'key'
        self.key_path.write_text(KEY + '\n')
        self.enterContext(patch.object(healthcheck, 'health_error', return_value=None))
        self.create_database()
        media = subtitle_files.Media((self.temp,), self.temp / '.ready')
        self.server = status_api.serve('127.0.0.1', 0, self.db_path, media, INFO, key_path=self.key_path)
        self.addCleanup(status_api.stop, self.server)

    def create_database(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute('CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            subtitle_queue.initialize(db)
            db.execute('''
                INSERT INTO subtitle_jobs(file_id, path, imported_at, modified_at, size, backfill, status, skip_reason)
                VALUES ('7', '/media/fixture.mkv', 1, 'fixture', 16, 0, 'skipped', 'little_speech')
            ''')

    def request(self, path, *, key=KEY, method='GET', body=None):
        with closing(http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)) as connection:
            connection.request(method, path, body, headers={'ApiKey': key} if key is not None else {})
            response = connection.getresponse()
            return response.status, json.loads(response.read())

    def test_requests_need_the_current_key(self):
        unauthorized = (401, {'error': 'unauthorized'})
        self.assertEqual(self.request('/v1/status', key=None), unauthorized)
        self.assertEqual(self.request('/v1/status', key='wrong'), unauthorized)
        self.assertEqual(self.request('/v1/unknown', key='wrong'), unauthorized)
        self.key_path.write_text('changed')
        self.assertEqual(self.request('/v1/status'), unauthorized)
        self.assertEqual(self.request('/v1/status', key='changed')[0], 200)
        for prepare in (lambda: self.key_path.write_text('\n'), self.key_path.unlink):
            prepare()
            self.assertEqual(self.request('/v1/status', key=''), (503, {'error': 'no_api_key'}))

    def test_status_jobs_and_files(self):
        status, body = self.request('/v1/status')
        self.assertEqual((status, body['api'], body['version'], body['mode'], body['health']),
                         (200, 1, '4.9', 'apply', None))
        self.assertTrue(body['enabled'])
        self.assertEqual(body['subtitles']['counts']['skipped'], 1)
        status, body = self.request('/v1/jobs?state=skipped')
        self.assertEqual((status, body['total'], body['jobs'][0]['file_id']), (200, 1, '7'))
        status, body = self.request('/v1/files?id=7&id=8')
        self.assertEqual((status, [record['state'] for record in body['files']]), (200, ['skipped', 'not_monitored']))

    def post(self, body, *, path='/v1/requests', **options):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        return self.request(path, method='POST', body=body, **options)

    def requests(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute('SELECT file_id, action FROM subtitle_requests').fetchall()

    def add_finished(self):
        (self.temp / '.ready').touch()
        video = self.temp / 'fixture.mkv'
        video.write_bytes(b'disposable media')
        media = subtitle_files.Media((self.temp,), self.temp / '.ready')
        with closing(sqlite3.connect(self.db_path)) as db:
            with media.directory(self.temp) as fd:
                output = subtitle_files.stage(db, media, fd, video, subtitle_files.signature(fd, video.name), b'caption')
            subtitle_files.publish(db, media, output)
            with db:
                db.execute("UPDATE subtitle_jobs SET path=?, status='finished', skip_reason=NULL", (str(video),))

    def test_a_request_is_stored_and_can_be_cancelled(self):
        self.add_finished()
        self.assertEqual(self.request('/v1/files?id=7')[1]['files'][0]['actions'], ['remove', 'regenerate'])
        status, body = self.post({'file_id': '7', 'action': 'remove'})
        self.assertEqual((status, body['enabled'], body['files'][0]['request']['action']), (200, True, 'remove'))
        self.assertEqual(self.requests(), [('7', 'remove')])
        status, body = self.post({'file_id': '7', 'action': 'cancel'})
        self.assertEqual((status, body['files'][0]['request']), (200, None))
        self.assertEqual(self.requests(), [])
        self.assertTrue((self.temp / 'fixture.en.srt').exists() or (self.temp / 'fixture.srt').exists())

    def test_requests_that_cannot_be_stored(self):
        self.add_finished()
        valid = {'file_id': '7', 'action': 'remove'}
        self.assertEqual(self.post(valid, key='wrong'), (401, {'error': 'unauthorized'}))
        self.assertEqual(self.post({'file_id': '7', 'action': 'restore'}), (409, {'error': 'no_saved_caption'}))
        for body in (b'', b'{', b'\xff', [], None, 'remove', {'file_id': 7, 'action': 'remove'},
                     {'file_id': 'x', 'action': 'remove'}, {'file_id': '7', 'action': 'delete'},
                     {'file_id': '7', 'action': ['remove']}, {**valid, 'more': 'x' * status_api.MAX_BODY}):
            with self.subTest(body=body):
                self.assertEqual(self.post(body), (400, {'error': 'bad_request'}))
        self.assertEqual(self.request('/v1/files', method='POST', body=b'{}'), (405, {'error': 'method_not_allowed'}))
        self.assertEqual(self.request('/v1/requests'), (405, {'error': 'method_not_allowed'}))
        with patch.dict(self.server.info, manage=False):
            self.assertEqual(self.post(valid), (409, {'error': 'changes_off'}))
            self.assertEqual(self.request('/v1/files?id=7')[1]['files'][0]['actions'], [])
        self.assertEqual(self.requests(), [])

    def add_folder(self, name='download', *, manage=True):
        root = self.temp / 'external'
        folder = root / name
        folder.mkdir(parents=True)
        (folder / 'notes.txt').write_text('fixture')
        (self.temp / '.ready').touch()
        reports = directory_reports.DirectoryReports(
            subtitle_files.Media((root,), self.temp / '.ready'), automation.EXTENSIONS, 0)
        with closing(sqlite3.connect(self.db_path)) as db:
            directory_reports.initialize(db)
            reports.note(folder, media_removed=True)
            reports.settle(db)
        self.server.folders = folder_review.FolderReview(reports, (root,), manage=manage)
        return folder

    def test_leftover_folders_are_listed_and_managed(self):
        folder = self.add_folder('ž' * 80)
        with patch.object(self.server.folders, 'wait', 0):
            self.assertEqual(self.request('/v1/status')[1]['folders'], {'review': 1, 'kept': 0})
            status, body = self.request('/v1/folders?view=review&limit=10')
            shown, = body['folders']
            self.assertEqual((status, body['total'], shown['path'], shown['files'], shown['delete']),
                             (200, 1, str(folder), [{'name': 'notes.txt', 'size': 7}], True))
            choice = {'path': shown['path'], 'fingerprint': shown['fingerprint']}
            for action, view in (('keep', 'kept'), ('show', 'review')):
                status, body = self.post({**choice, 'action': action}, path='/v1/folders')
                self.assertEqual((status, body['counts'][view]), (200, 1))
                self.assertEqual(self.request(f'/v1/folders?view={view}')[1]['total'], 1)
            self.assertEqual(self.post({**choice, 'fingerprint': '0' * 64, 'action': 'delete'}, path='/v1/folders'),
                             (409, {'error': 'folder_changed'}))
            status, body = self.post({**choice, 'action': 'delete'}, path='/v1/folders')
            self.assertEqual((status, body['removed'], body['folder_removed'], body['counts']),
                             (200, 1, True, {'review': 0, 'kept': 0}))
        self.assertFalse(folder.exists())

    def test_a_folder_can_be_deleted_without_waiting(self):
        folder = self.add_folder()
        shown, = self.request('/v1/folders?view=review')[1]['folders']
        self.assertEqual(shown['reason'], 'changed_recently')
        choice = {'path': shown['path'], 'fingerprint': shown['fingerprint'], 'action': 'delete'}
        for refused in ({}, {'skip_wait': False}):
            self.assertEqual(self.post({**choice, **refused}, path='/v1/folders'), (409, {'error': 'changed_recently'}))
        self.assertEqual(self.post({**choice, 'skip_wait': 'yes'}, path='/v1/folders'), (400, {'error': 'bad_request'}))
        self.assertTrue(folder.exists())
        self.assertEqual(self.post({**choice, 'skip_wait': True}, path='/v1/folders')[1]['removed'], 1)
        self.assertFalse(folder.exists())

    def test_folder_requests_that_are_refused(self):
        self.assertIsNone(self.request('/v1/status')[1]['folders'])
        self.assertEqual(self.request('/v1/folders?view=review'), (409, {'error': 'folders_off'}))
        folder = self.add_folder(manage=False)
        valid = {'path': str(folder), 'fingerprint': '0' * 64, 'action': 'delete'}
        self.assertEqual(self.request('/v1/folders?view=review')[1]['folders'][0]['reason'], 'changes_off')
        self.assertEqual(self.post(valid, path='/v1/folders'), (409, {'error': 'changes_off'}))
        self.assertEqual(self.post(valid, path='/v1/folders', key='wrong'), (401, {'error': 'unauthorized'}))
        self.server.folders.manage = True
        for change in ({'path': 7}, {'path': '\udcff'}, {'path': None}, {'fingerprint': 7}, {'action': 'purge'},
                       {'action': ['delete']}):
            with self.subTest(change=change):
                self.assertEqual(self.post({**valid, **change}, path='/v1/folders'), (400, {'error': 'bad_request'}))
        self.assertEqual(self.request('/v1/folders?view=all'), (400, {'error': 'bad_request'}))
        (self.temp / '.ready').unlink()
        self.assertEqual(self.request('/v1/folders?view=review'), (409, {'error': 'storage_unavailable'}))
        self.assertTrue((folder / 'notes.txt').exists())

    def test_work_is_paused_and_resumed(self):
        self.assertTrue(self.request('/v1/status')[1]['manage'])
        for paused, scope in ((True, 'all'), (True, 'all'), (False, 'none')):
            status, body = self.post({'paused': paused}, path='/v1/pause')
            self.assertEqual((status, body['subtitles']['pause'], body['enabled'], body['version']),
                             (200, scope, True, '4.9'))
            self.assertEqual(self.request('/v1/status')[1], body)
        with closing(sqlite3.connect(self.db_path)) as db:
            subtitle_queue.set_pause(db, 'backfill')
        self.assertEqual(self.post({'paused': False}, path='/v1/pause')[1]['subtitles']['pause'], 'none')

    def set_failed(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("UPDATE subtitle_jobs SET status='failed', skip_reason=NULL")

    def test_failed_videos_are_retried(self):
        for body in ({'file_id': '7'}, {'all_failed': True}):
            with self.subTest(body):
                self.set_failed()
                page = self.request('/v1/jobs?state=failed')[1]
                self.assertEqual((page['retryable'], page['jobs'][0]['retry']), (1, True))
                self.assertEqual(self.post(body, path='/v1/retry'), (200, {'retried': 1, 'enabled': True}))
                self.assertEqual(self.request('/v1/status')[1]['subtitles']['counts']['pending'], 1)
        self.assertEqual(self.post({'file_id': '7'}, path='/v1/retry'), (409, {'error': 'nothing_to_retry'}))
        self.assertEqual(self.post({'all_failed': True}, path='/v1/retry'), (200, {'retried': 0, 'enabled': True}))

    def test_queue_changes_that_are_refused(self):
        self.set_failed()
        before = self.request('/v1/status')[1]
        for path, valid, invalid in (
            ('/v1/pause', {'paused': True}, (b'', b'{', [], {}, {'paused': 1}, {'paused': 'all'}, {'paused': None})),
            ('/v1/retry', {'file_id': '7'}, (b'', [], {}, {'file_id': 7}, {'file_id': '../7'}, {'all_failed': False},
                                             {'all_failed': 1}, {'all_failed': True, 'file_id': '7'})),
        ):
            with self.subTest(path):
                self.assertEqual(self.post(valid, path=path, key='wrong'), (401, {'error': 'unauthorized'}))
                self.assertEqual(self.request(path), (405, {'error': 'method_not_allowed'}))
                for body in (*invalid, {**valid, 'more': 'x' * status_api.MAX_BODY}):
                    self.assertEqual(self.post(body, path=path), (400, {'error': 'bad_request'}), body)
                with patch.dict(self.server.info, manage=False):
                    self.assertEqual(self.post(valid, path=path), (409, {'error': 'changes_off'}))
        with patch.dict(self.server.info, manage=False):
            self.assertFalse(self.request('/v1/status')[1]['manage'])
            self.assertFalse(self.request('/v1/jobs?state=failed')[1]['jobs'][0]['retry'])
        self.assertEqual(self.request('/v1/status')[1], before)

    def test_a_length_the_body_does_not_have(self):
        for length in ('x', '-1', '²'):
            with self.subTest(length), socket.create_connection(('127.0.0.1', self.server.server_port), timeout=5) as client:
                client.sendall(f'POST /v1/requests HTTP/1.0\r\nApiKey: {KEY}\r\nContent-Length: {length}\r\n\r\n'
                               .encode('latin-1', 'replace'))
                self.assertIn(b' 400 ', client.recv(1024))

    def test_a_long_body_is_not_read_before_the_key_is_checked(self):
        with socket.create_connection(('127.0.0.1', self.server.server_port), timeout=5) as client:
            client.sendall(b'POST /v1/requests HTTP/1.0\r\nApiKey: wrong\r\nContent-Length: 999999999\r\n\r\n'
                           + b'x' * status_api.MAX_BODY)
            self.assertIn(b' 401 ', client.recv(1024))

    def test_bad_requests_are_rejected(self):
        many = '&'.join(f'id={number}' for number in range(21))
        for path in ('/v1/jobs', '/v1/jobs?state=other', '/v1/jobs?state=skipped&limit=0',
                     '/v1/jobs?state=skipped&limit=101', '/v1/jobs?state=skipped&offset=-1',
                     '/v1/jobs?state=skipped&offset=99999999999999999999', '/v1/jobs?state=skipped&limit=x',
                     '/v1/files', '/v1/files?id=x', '/v1/files?id=%C2%B2', f'/v1/files?{many}'):
            with self.subTest(path):
                self.assertEqual(self.request(path), (400, {'error': 'bad_request'}))
        self.assertEqual(self.request('/v1/other'), (404, {'error': 'not_found'}))
        self.assertEqual(self.request('/v1/status', method='POST'), (405, {'error': 'method_not_allowed'}))

    def test_a_missing_database_does_not_stop_the_server(self):
        self.db_path.unlink()
        with self.assertLogs('stash-automation.api', 'ERROR'):
            self.assertEqual(self.request('/v1/status'), (503, {'error': 'unavailable'}))
        self.assertFalse(self.db_path.exists())
        self.create_database()
        self.assertEqual(self.request('/v1/status')[0], 200)

    def test_the_api_cannot_write(self):
        with status_api.read_only(self.db_path) as db, self.assertRaises(sqlite3.OperationalError):
            db.execute("INSERT INTO settings VALUES ('key', 'value')")

    def test_slow_clients_are_limited_and_dropped(self):
        self.enterContext(patch.object(status_api, 'MAX_CONNECTIONS', 2))
        self.enterContext(patch.object(status_api, 'REQUEST_SECONDS', 0.6))
        media = subtitle_files.Media((self.temp,), self.temp / '.ready')
        self.server = status_api.serve('127.0.0.1', 0, self.db_path, media, INFO, key_path=self.key_path)
        self.addCleanup(status_api.stop, self.server)
        clients = [self.enterContext(closing(socket.create_connection(('127.0.0.1', self.server.server_port), 5)))
                   for _ in range(2)]
        for client in clients:
            client.sendall(b'GET /v1/status HTTP/1.1\r\nX: ')
        time.sleep(0.2)
        with closing(socket.create_connection(('127.0.0.1', self.server.server_port), 5)) as extra:
            extra.settimeout(0.3)
            self.assertEqual(extra.recv(1), b'')  # Closed at once instead of waiting for a free place.
        started = time.monotonic()
        while time.monotonic() - started < 3:
            try:
                for client in clients:
                    client.sendall(b'x')  # Steady progress must not extend the deadline.
            except OSError:
                break
            time.sleep(0.05)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.request('/v1/status')[0], 200)

    def test_clients_that_hang_up_are_not_logged(self):
        release = threading.Event()
        with (patch.object(status_api.subtitle_status, 'overview', side_effect=lambda *_: release.wait(5) and {}),
              self.assertNoLogs('stash-automation.api')):
            client = socket.create_connection(('127.0.0.1', self.server.server_port), 5)
            client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
            client.sendall(f'GET /v1/status HTTP/1.1\r\nApiKey: {KEY}\r\n\r\n'.encode())
            time.sleep(0.2)
            client.close()  # Resets the connection before the answer is ready.
            release.set()
            time.sleep(0.3)

    def test_a_thread_that_cannot_start_is_logged(self):
        with (patch.object(status_api.threading.Thread, 'start', side_effect=RuntimeError("can't start new thread")),
              self.assertLogs('stash-automation.api', 'ERROR')):
            with closing(socket.socket()) as probe:
                probe.bind(('127.0.0.1', 0))
                port = probe.getsockname()[1]
            self.assertIsNone(status_api.start(str(port), self.db_path, None, INFO, host='127.0.0.1'))
        with closing(socket.socket()) as probe:
            probe.bind(('127.0.0.1', port))  # The port was released.

    def test_every_answer_says_whether_subtitles_are_on(self):
        self.assertTrue(self.request('/v1/jobs?state=skipped')[1]['enabled'])
        self.server.info = dict(INFO, subtitles_enabled=False)
        self.assertFalse(self.request('/v1/jobs?state=skipped')[1]['enabled'])
        self.assertFalse(self.request('/v1/files?id=7')[1]['enabled'])

    def test_invalid_or_busy_port_is_logged(self):
        def start(port):
            return status_api.start(port, self.db_path, None, INFO, key_path=self.key_path, host='127.0.0.1')

        with self.assertNoLogs('stash-automation.api'):
            self.assertIsNone(start(''))
        for port in ('abc', '0', '70000', str(self.server.server_port)):
            with self.subTest(port), self.assertLogs('stash-automation.api', 'ERROR'):
                self.assertIsNone(start(port))
        with closing(socket.socket()) as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        server = start(str(port))
        self.assertIsNotNone(server)
        status_api.stop(server)

    def test_main_runs_with_or_without_the_api(self):
        for server in (None, Mock()):
            observer = Mock(emitters=[Mock()])
            stop = Mock()
            stop.wait.side_effect = [False, True]
            stop.is_set.return_value = False
            stable = Mock()
            with (self.subTest(server=server),
                  patch.multiple(automation, ROOTS=(self.temp,), SUBTITLES_ENABLED=False, stop=stop, database=Mock(),
                                 legacy_cleanup_tasks=Mock(), release_lost_tasks=Mock(), Observer=Mock(return_value=observer), reconcile=Mock(),
                                 stable_events=stable, stable_directories=Mock(), schedule_rescan=Mock(),
                                 schedule_maintenance=Mock(), advance=Mock()),
                  patch.object(automation.signal, 'signal'), patch.object(healthcheck, 'Heartbeat'),
                  patch.object(healthcheck, 'clear_heartbeat'),
                  patch.object(status_api, 'start', return_value=server) as start,
                  patch.object(status_api, 'stop') as close):
                automation.main()
                stable.assert_called_once()
                self.assertEqual(start.call_args.args[3],
                                 dict(version=automation.VERSION, mode='dry-run', subtitles_enabled=False,
                                  manage=False, caption_policy=None))
                close.assert_called_once_with(server)


if __name__ == '__main__':
    unittest.main()
