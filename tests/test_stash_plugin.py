from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / 'plugin' / 'stash-automation' / 'stash_automation.py'
KEY = 'fixture-secret-key'


class Handler(BaseHTTPRequestHandler):
    def answer(self):
        length = int(self.headers.get('Content-Length', 0))
        self.server.requests.append((self.path, dict(self.headers), self.rfile.read(length)))
        status, headers, body = self.server.answer
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

    do_GET = do_POST = answer

    def log_message(self, *args):
        pass


class StashPluginTests(unittest.TestCase):
    def setUp(self):
        self.stash = self.fake()
        self.sidecar = self.fake()
        self.sidecar.answer = (200, {}, {'api': 1, 'version': '4.8'})
        self.configure()

    def fake(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.requests = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def configure(self, *, key=KEY, **settings):
        settings = settings or {'address': f'http://127.0.0.1:{self.sidecar.server_port}'}
        self.stash.answer = (200, {}, {'data': {'configuration': {
            'general': {'apiKey': key}, 'plugins': {'stash-automation': settings}}}})

    def run_plugin(self, *, host='127.0.0.1', env=None, **args):
        connection = {'Scheme': 'http', 'Host': host, 'Port': self.stash.server_port,
                      'SessionCookie': {'Name': 'session', 'Value': 'fixture-session'}}
        result = subprocess.run([sys.executable, '-B', str(SCRIPT)], text=True, capture_output=True, timeout=20,
                                input=json.dumps({'server_connection': connection, 'args': args}),
                                env={**os.environ, **(env or {})})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(KEY, result.stdout + result.stderr)
        return json.loads(result.stdout)['output']

    def test_operations_reach_the_matching_path(self):
        for args, path in (
            (dict(operation='status'), '/v1/status'),
            (dict(operation='jobs', state='skipped', offset=50), '/v1/jobs?state=skipped&limit=50&offset=50'),
            (dict(operation='files', ids=['7', '8']), '/v1/files?id=7&id=8'),
            (dict(operation='folders', view='kept', offset=50), '/v1/folders?view=kept&limit=50&offset=50'),
        ):
            with self.subTest(args):
                self.sidecar.requests.clear()
                self.assertEqual(self.run_plugin(**args), {'ok': True, 'data': {'api': 1, 'version': '4.8'}})
                (requested, headers, _), = self.sidecar.requests
                self.assertEqual((requested, headers['Apikey' if 'Apikey' in headers else 'ApiKey']), (path, KEY))
        self.assertEqual(self.stash.requests[0][0], '/graphql')
        self.assertEqual(self.stash.requests[0][1]['Cookie'], 'session=fixture-session')

    def test_a_change_is_posted_as_json(self):
        for args, path, body in (
            (dict(operation='request', id='7', action='remove'), '/v1/requests', {'file_id': '7', 'action': 'remove'}),
            (dict(operation='pause', paused=True), '/v1/pause', {'paused': True}),
            (dict(operation='pause', paused=False), '/v1/pause', {'paused': False}),
            (dict(operation='retry', id='7'), '/v1/retry', {'file_id': '7'}),
            (dict(operation='retry_failed'), '/v1/retry', {'all_failed': True}),
            (dict(operation='folder', path='/media/ž', fingerprint='0a', action='keep'), '/v1/folders',
             {'path': '/media/ž', 'fingerprint': '0a', 'action': 'keep'}),
            (dict(operation='folder', path='/media', fingerprint='0a', action='delete', skip_wait=True), '/v1/folders',
             {'path': '/media', 'fingerprint': '0a', 'action': 'delete', 'skip_wait': True}),
        ):
            with self.subTest(args):
                self.sidecar.requests.clear()
                self.assertTrue(self.run_plugin(**args)['ok'])
                (requested, headers, sent), = self.sidecar.requests
                self.assertEqual((requested, headers['Content-Type'], json.loads(sent)), (path, 'application/json', body))
        self.sidecar.answer = (409, {}, {'error': 'caption_edited_or_missing'})
        self.assertEqual(self.run_plugin(operation='request', id='7', action='remove'),
                         {'ok': False, 'error': 'refused', 'detail': 'caption_edited_or_missing'})

    def test_problems_have_their_own_code(self):
        for answer, code in (
            ((401, {}, {'error': 'unauthorized'}), 'rejected'),
            ((503, {}, {'error': 'no_api_key'}), 'rejected'),
            ((503, {}, {'error': 'unavailable'}), 'sidecar_error'),
            ((404, {}, {'error': 'not_found'}), 'mismatch'),
            ((200, {}, {'api': 2}), 'mismatch'),
            ((200, {}, b'not json'), 'sidecar_error'),
            ((200, {}, b'[]'), 'sidecar_error'),
        ):
            with self.subTest(answer=answer):
                self.sidecar.answer = answer
                result = self.run_plugin(operation='status')
                self.assertEqual((result['ok'], result['error']), (False, code))
        with closing(socket.socket()) as probe:
            probe.bind(('127.0.0.1', 0))
            closed = probe.getsockname()[1]
        for address in (f'http://127.0.0.1:{closed}', 'not an address', 'file:///etc/hostname', 'http://[bad',
                        'http://127.0.0.1:99x', 'http://127.0.0.1 x:80', 'http://a..b'):
            with self.subTest(address):
                self.configure(address=address)
                self.assertEqual(self.run_plugin(operation='status')['error'], 'unreachable')

    def test_an_address_that_is_not_a_web_server(self):
        listener = self.enterContext(closing(socket.create_server(('127.0.0.1', 0))))

        def answer():
            connection, _ = listener.accept()
            with connection:
                connection.recv(1024)
                connection.sendall(b'something else\r\n')

        threading.Thread(target=answer, daemon=True).start()
        self.configure(address=f'http://127.0.0.1:{listener.getsockname()[1]}')
        self.assertEqual(self.run_plugin(operation='status')['error'], 'unreachable')

    def test_a_missing_key_or_failing_stash(self):
        self.configure(key='')
        self.assertEqual(self.run_plugin(operation='status')['error'], 'no_api_key')
        for answer in ((500, {}, {}), (200, {}, {'errors': [{'message': 'fixture'}]}), (200, {}, b'')):
            self.stash.answer = answer
            self.assertEqual(self.run_plugin(operation='status')['error'], 'stash_error')
        self.assertFalse(self.sidecar.requests)

    def test_unknown_operations_and_arguments_are_refused(self):
        for args in ({}, dict(operation='folders', view='all'), dict(operation='folders'),
                     dict(operation='folder', path=7, fingerprint='0a', action='keep'),
                     dict(operation='folder', path='/media', fingerprint='0a', action='purge'),
                     dict(operation='folder', path='/media', action='delete'),
                     dict(operation='folder', path='/media', fingerprint='0a', action='delete', skip_wait='yes'),
                     dict(operation='delete'), dict(operation='jobs'), dict(operation='jobs', state='a&b=c'),
                     dict(operation='jobs', state='failed', offset=-1), dict(operation='jobs', state='failed', offset='x'),
                     dict(operation='files'), dict(operation='files', ids='7'), dict(operation='files', ids=['../status']),
                     dict(operation='files', ids=[str(number) for number in range(21)]),
                     dict(operation='request', id='7'), dict(operation='request', id=7, action='remove'),
                     dict(operation='request', id='7', action='delete'), dict(operation='request', id='7', action=['remove']),
                     dict(operation='pause'), dict(operation='pause', paused='all'), dict(operation='pause', paused=1),
                     dict(operation='retry'), dict(operation='retry', id=7), dict(operation='retry', id='../status')):
            with self.subTest(args):
                self.assertEqual(self.run_plugin(**args)['error'], 'bad_request')
        self.assertFalse(self.sidecar.requests)

    def test_redirects_are_not_followed(self):
        other = self.fake()
        self.sidecar.answer = (302, {'Location': f'http://127.0.0.1:{other.server_port}/'}, b'')
        self.assertEqual(self.run_plugin(operation='status')['error'], 'sidecar_error')
        self.assertFalse(other.requests)

    def test_proxy_settings_are_ignored(self):
        proxy = self.fake()
        address = f'http://127.0.0.1:{proxy.server_port}'
        self.assertTrue(self.run_plugin(operation='status', env={
            'http_proxy': address, 'HTTP_PROXY': address, 'no_proxy': '', 'NO_PROXY': ''})['ok'])
        self.assertFalse(proxy.requests)

    def test_address_with_a_trailing_slash_or_empty(self):
        self.configure(address=f' http://127.0.0.1:{self.sidecar.server_port}/ ')
        self.assertTrue(self.run_plugin(operation='status')['ok'])
        self.assertEqual(self.sidecar.requests[0][0], '/v1/status')
        self.configure(address='')
        result = self.run_plugin(operation='status')
        self.assertEqual(result['error'], 'unreachable')
        self.assertIn('http://stash-automation:9998', result['detail'])

    def test_any_listen_address_means_this_machine(self):
        self.assertTrue(self.run_plugin(operation='status', host='0.0.0.0')['ok'])


if __name__ == '__main__':
    unittest.main()
