from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import requests

import automation

POST = requests.post  # The tests replace it with a mock.


def answer(status, body=None):
    response = requests.Response()
    response.status_code = status
    response._content = b'<html>' if body is None else body
    return response


class FirstRunTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.key = Path(temporary.name) / 'key'
        self.key.write_text('secret')
        for name, value in {'KEY_PATH': self.key, 'URL': 'http://stash.test:9999/graphql'}.items():
            patcher = patch.object(automation, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(automation.requests, 'post')
        self.post = patcher.start()
        self.addCleanup(patcher.stop)

    def explained(self):
        with self.assertRaises(Exception) as caught:
            automation.gql(automation.JOBS)
        return automation.explain(caught.exception)

    def test_common_setup_mistakes_are_explained(self):
        for reply, expected in (
            (answer(401), 'rejected the API key'),
            (requests.ConnectionError('refused'), 'Cannot reach Stash at http://stash.test:9999/graphql'),
            (requests.Timeout(), 'Cannot reach Stash at http://stash.test:9999/graphql'),
            (answer(200), 'must end in /graphql'),
            (answer(404), 'must end in /graphql'),
            (answer(502), 'HTTP 502'),
        ):
            with self.subTest(expected=expected):
                self.post.side_effect = [reply]
                self.assertIn(expected, self.explained())
        self.key.unlink()
        self.assertIn(str(self.key), self.explained())
        self.key.mkdir()  # Docker creates a directory for a bind mount without a source.
        self.assertIn(str(self.key), self.explained())

    def test_a_wrong_port_and_a_wrong_name_are_told_apart(self):
        with socket.socket() as closed:
            closed.bind(('127.0.0.1', 0))  # Bound but not listening, so connections are refused.
            port = closed.getsockname()[1]
            for url, expected in ((f'http://127.0.0.1:{port}/graphql', f'nothing answers on port {port}'),
                                  ('http://stash.invalid:9999/graphql', 'no container named stash.invalid')):
                with self.subTest(url=url), patch.object(automation, 'URL', url):
                    self.post.side_effect = POST
                    explained = self.explained()
                    self.assertIn(f'Cannot reach Stash at {url}', explained)
                    self.assertIn(expected, explained)

    def test_explanations_never_contain_the_key(self):
        self.post.side_effect = requests.ConnectionError('refused')
        self.assertNotIn('secret', self.explained())

    def test_other_errors_keep_their_traceback(self):
        self.post.side_effect = [answer(200, b'{"errors": [{"message": "bad field"}]}')]
        self.assertIsNone(self.explained())
        self.assertIsNone(automation.explain(FileNotFoundError(2, 'missing', '/media/library')))

    def test_startup_waits_for_stash(self):
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.return_value = False
        reconcile = Mock(side_effect=[requests.ConnectionError(), requests.ConnectionError(), None])
        with (patch.multiple(automation, reconcile=reconcile, stop=stop),
              self.assertLogs(automation.log, 'ERROR') as logs):
            self.assertTrue(automation.wait_for_stash(Mock()))
        self.assertEqual(reconcile.call_count, 3)
        self.assertEqual(len(logs.output), 2)
        self.assertNotIn('Traceback', ''.join(logs.output))

    def test_startup_can_be_stopped_while_it_waits(self):
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        with (patch.multiple(automation, reconcile=Mock(side_effect=requests.ConnectionError()), stop=stop),
              self.assertLogs(automation.log, 'ERROR')):
            self.assertFalse(automation.wait_for_stash(Mock()))

    def test_unexpected_startup_errors_still_stop_the_sidecar(self):
        with patch.object(automation, 'reconcile', side_effect=ZeroDivisionError), self.assertRaises(ZeroDivisionError):
            automation.wait_for_stash(Mock())

    def test_watched_directory_outside_the_stash_library_is_reported(self):
        def library(*paths):
            return {'configuration': {'general': {'stashes': [{'path': path} for path in paths]}}}

        roots = (Path('/media/library'), Path('/data/other'))
        for paths, reported in (
            (('/media', '/data/other/sub'), []),
            (('/media/library/', '/data/other'), []),
            (('/data',), ['/media/library']),
            (('/media/library-2',), ['/media/library', '/data/other']),
        ):
            with (self.subTest(paths=paths), patch.multiple(automation, ROOTS=roots, gql=Mock(return_value=library(*paths))),
                  patch.object(automation.log, 'warning') as warning):
                automation.check_library_paths()
                self.assertEqual([call.args[1] for call in warning.call_args_list], [Path(path) for path in reported])

    def test_library_check_never_stops_the_sidecar(self):
        with patch.object(automation, 'gql', side_effect=RuntimeError):
            automation.check_library_paths()


if __name__ == '__main__':
    unittest.main()
