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
import healthcheck
import status_api
import subtitle_files
import subtitle_queue


KEY = 'fixture-key'
INFO = dict(version='4.8', mode='apply', subtitles_enabled=True)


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

    def request(self, path, *, key=KEY, method='GET'):
        with closing(http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)) as connection:
            connection.request(method, path, headers={'ApiKey': key} if key is not None else {})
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
                         (200, 1, '4.8', 'apply', None))
        self.assertTrue(body['enabled'])
        self.assertEqual(body['subtitles']['counts']['skipped'], 1)
        status, body = self.request('/v1/jobs?state=skipped')
        self.assertEqual((status, body['total'], body['jobs'][0]['file_id']), (200, 1, '7'))
        status, body = self.request('/v1/files?id=7&id=8')
        self.assertEqual((status, [record['state'] for record in body['files']]), (200, ['skipped', 'not_monitored']))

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
            stable = Mock()
            with (self.subTest(server=server),
                  patch.multiple(automation, ROOTS=(self.temp,), SUBTITLES_ENABLED=False, stop=stop, database=Mock(),
                                 legacy_cleanup_tasks=Mock(), Observer=Mock(return_value=observer), reconcile=Mock(),
                                 stable_events=stable, stable_directories=Mock(), schedule_rescan=Mock(),
                                 schedule_maintenance=Mock(), advance=Mock()),
                  patch.object(automation.signal, 'signal'), patch.object(healthcheck, 'Heartbeat'),
                  patch.object(healthcheck, 'clear_heartbeat'),
                  patch.object(status_api, 'start', return_value=server) as start,
                  patch.object(status_api, 'stop') as close):
                automation.main()
                stable.assert_called_once()
                self.assertEqual(start.call_args.args[3],
                                 dict(version=automation.VERSION, mode='dry-run', subtitles_enabled=False))
                close.assert_called_once_with(server)


if __name__ == '__main__':
    unittest.main()
