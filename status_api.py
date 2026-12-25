"""Optional HTTP API for the Stash plugin.

It reports the queue, pauses it, retries videos, and manages folders with leftover files. Requests that change a
caption are stored for the subtitle worker.
It runs beside the sidecar's own work. A problem here is logged and never stops that work.
"""

from contextlib import closing
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import socket
import sqlite3
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

import folder_review
import healthcheck
from subtitle_files import valid_text
import subtitle_queue
import subtitle_requests
import subtitle_retry
import subtitle_status


API_VERSION = 1
KEY_PATH = Path('/run/secrets/stash_api_key')
MAX_JOBS = 100
MAX_FILES = 20
MAX_BODY = 32 * 1024  # Room for a long folder path.
MAX_CONNECTIONS = 8
REQUEST_SECONDS = 10
log = logging.getLogger('stash-automation.api')


class RequestError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def valid_id(value):
    return isinstance(value, str) and value.isascii() and value.isdigit()


def read_only(db_path):
    return closing(sqlite3.connect(f'{db_path.resolve().as_uri()}?mode=ro', uri=True, timeout=5))


def whole_number(query, name, default, low, high):
    text = query.get(name, [str(default)])[-1]
    if not (text.isascii() and text.isdigit() and len(text) <= 10 and low <= int(text) <= high):
        raise RequestError(400, 'bad_request')
    return int(text)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.respond(self.answer)

    def do_POST(self):
        self.respond(self.change)

    def respond(self, action):
        try:
            status, body = 200, action()
        except RequestError as error:
            status, body = error.status, {'error': error.code}
        except folder_review.Refused as error:
            status, body = 409, {'error': error.code}
        except (OSError, sqlite3.Error):
            log.exception('Could not answer an API request')
            status, body = 503, {'error': 'unavailable'}
        self.reply(status, body)

    def answer(self):
        self.authorize()
        url = urlsplit(self.path)
        route = {'/v1/status': self.get_status, '/v1/jobs': self.get_jobs, '/v1/files': self.get_files,
                 '/v1/folders': self.get_folders}.get(url.path)
        if url.path in ('/v1/requests', '/v1/pause', '/v1/retry'):
            raise RequestError(405, 'method_not_allowed')
        if route is None:
            raise RequestError(404, 'not_found')
        with read_only(self.server.db_path) as db:
            db.execute('BEGIN')  # Answer from one moment in the queue.
            return dict(route(db, parse_qs(url.query)), enabled=self.server.info['subtitles_enabled'])

    def read_body(self):
        length = self.headers.get('Content-Length', '')
        if not (length.isascii() and length.isdigit() and len(length) <= 10):
            return None
        body = self.rfile.read(min(int(length), MAX_BODY))
        return body if int(length) <= MAX_BODY else None

    def change(self):
        # Read the body first. Closing the connection before that could lose the answer.
        body = self.read_body()
        self.authorize()
        route = {'/v1/requests': self.store_request, '/v1/pause': self.set_pause, '/v1/retry': self.retry,
                 '/v1/folders': self.change_folder}.get(self.path)
        if route is None:
            raise RequestError(405, 'method_not_allowed')
        try:
            request = json.loads(body or b'')
        except ValueError:
            raise RequestError(400, 'bad_request') from None
        if not isinstance(request, dict):
            raise RequestError(400, 'bad_request')
        return dict(route(request), enabled=self.server.info['subtitles_enabled'])

    def writable(self):
        if not self.server.info['manage']:
            raise RequestError(409, 'changes_off')
        return closing(sqlite3.connect(self.server.db_path, timeout=5))

    def store_request(self, request):
        file_id, action = request.get('file_id'), request.get('action')
        if not valid_id(file_id) or action not in (*subtitle_requests.ACTIONS, 'cancel'):
            raise RequestError(400, 'bad_request')
        with self.writable() as db:
            problem = subtitle_requests.add(db, self.server.media, self.server.info['caption_policy'], file_id, action,
                                            now=time.time())
            if problem:
                raise RequestError(409, problem)
            return self.describe_files(db, [file_id])

    def set_pause(self, request):
        paused = request.get('paused')
        if not isinstance(paused, bool):
            raise RequestError(400, 'bad_request')
        with self.writable() as db:
            subtitle_queue.set_pause(db, 'all' if paused else 'none')
            log.info('Subtitle work %s from Stash', 'paused' if paused else 'resumed')
            return self.get_status(db, {})

    def retry(self, request):
        """Retry one video, or every failed one."""
        file_id, all_failed = request.get('file_id'), request.get('all_failed') is True
        if all_failed == ('file_id' in request) or not (all_failed or valid_id(file_id)):
            raise RequestError(400, 'bad_request')
        with self.writable() as db:
            if all_failed:
                retried = subtitle_retry.retry_failed(db)
            else:
                problem = subtitle_retry.retry(db, file_id)
                if problem:
                    raise RequestError(409, problem)
                retried = 1
            log.info('Videos put back in the subtitle queue from Stash: %d', retried)
            return dict(retried=retried)

    def folders(self):
        if self.server.folders is None:
            raise RequestError(409, 'folders_off')
        return self.server.folders

    def change_folder(self, request):
        path, fingerprint, action = (request.get(name) for name in ('path', 'fingerprint', 'action'))
        if (not isinstance(path, str) or not valid_text(path) or not isinstance(fingerprint, str)
                or action not in folder_review.ACTIONS or not isinstance(request.get('skip_wait', False), bool)):
            raise RequestError(400, 'bad_request')
        folders = self.folders()
        with closing(sqlite3.connect(self.server.db_path, timeout=5)) as db:
            result = folders.act(db, path, fingerprint, action, now=time.time(),
                                 skip_wait=request.get('skip_wait', False))
            return dict(result, counts=folders.counts(db))

    def refuse(self):
        self.reply(405, {'error': 'method_not_allowed'})

    do_PUT = do_PATCH = do_DELETE = refuse

    def authorize(self):
        try:
            # Read it for every request, so that a changed key works without a restart.
            key = self.server.key_path.read_text().strip()
        except OSError:
            key = ''
        if not key:
            raise RequestError(503, 'no_api_key')
        if not hmac.compare_digest(self.headers.get('ApiKey', '').encode(), key.encode()):
            raise RequestError(401, 'unauthorized')

    def get_status(self, db, query):
        info = self.server.info
        return dict(api=API_VERSION, version=info['version'], mode=info['mode'], health=healthcheck.health_error(),
                    manage=info['manage'], subtitles=subtitle_status.overview(db, time.time()),
                    folders=self.server.folders.counts(db) if self.server.folders else None)

    def get_jobs(self, db, query):
        state = query.get('state', [''])[-1]
        if state not in subtitle_status.STATES:
            raise RequestError(400, 'bad_request')
        return subtitle_status.jobs(db, state, limit=whole_number(query, 'limit', 50, 1, MAX_JOBS),
                                    offset=whole_number(query, 'offset', 0, 0, 10**9),
                                    manage=self.server.info['manage'])

    def get_folders(self, db, query):
        view = query.get('view', [''])[-1]
        if view not in folder_review.VIEWS:
            raise RequestError(400, 'bad_request')
        return self.folders().page(db, view, limit=whole_number(query, 'limit', 50, 1, MAX_JOBS),
                                   offset=whole_number(query, 'offset', 0, 0, 10**9), now=time.time())

    def get_files(self, db, query):
        file_ids = list(dict.fromkeys(query.get('id', [])))
        if not 0 < len(file_ids) <= MAX_FILES or not all(map(valid_id, file_ids)):
            raise RequestError(400, 'bad_request')
        return self.describe_files(db, file_ids)

    def describe_files(self, db, file_ids):
        info = self.server.info
        return dict(files=subtitle_status.files(db, self.server.media, file_ids,
                                                manage=info['manage'], policy=info['caption_policy']))

    def reply(self, status, body):
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        """Keep routine requests out of the sidecar's log."""


def hang_up(connection):
    try:
        connection.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass  # It is already closed.


class Server(ThreadingHTTPServer):
    """Limit connections and their time, so that a client cannot use up the sidecar's threads or files."""

    daemon_threads = True

    def __init__(self, *args):
        self.places = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(*args)

    def process_request(self, request, client_address):
        if not self.places.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.places.release()
            raise

    def process_request_thread(self, request, client_address):
        deadline = threading.Timer(REQUEST_SECONDS, hang_up, (request,))
        deadline.daemon = True
        try:
            deadline.start()
            super().process_request_thread(request, client_address)
        finally:
            deadline.cancel()
            self.places.release()

    def handle_error(self, request, client_address):
        if isinstance(sys.exception(), ConnectionError):
            return  # The client hung up.
        log.warning('An API request failed', exc_info=True)


def serve(host, port, db_path, media, info, *, folders=None, key_path=KEY_PATH):
    server = Server((host, port), Handler)
    server.db_path, server.media, server.info, server.key_path = db_path, media, info, key_path
    server.folders = folders
    try:
        threading.Thread(target=server.serve_forever, name='status-api', daemon=True).start()
    except RuntimeError:
        server.server_close()
        raise
    return server


def start(port_text, db_path, media, info, *, folders=None, key_path=KEY_PATH, host=''):
    """Start the API if a port is set. Return None if it is off or cannot start."""
    if not port_text:
        return None
    if not (port_text.isascii() and port_text.isdigit() and 0 < int(port_text) < 65536):
        log.error('AUTOMATION_API_PORT must be a port number from 1 to 65535; the API is off')
        return None
    try:
        server = serve(host, int(port_text), db_path, media, info, folders=folders, key_path=key_path)
    except (OSError, RuntimeError):
        log.exception('Could not start the API on port %s; other work can still proceed', port_text)
        return None
    log.info('API listening on port %s', port_text)
    return server


def stop(server):
    if server is not None:
        server.shutdown()
        server.server_close()
