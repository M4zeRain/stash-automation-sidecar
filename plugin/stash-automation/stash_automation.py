"""Pass a fixed set of requests from Stash's interface to the sidecar.

Stash runs this script for each request, with JSON on standard input. The Stash API key
proves the request to the sidecar and never leaves this script.
"""

from http.client import HTTPException
import json
import ssl
import sys
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener


PLUGIN_ID = 'stash-automation'
DEFAULT_ADDRESS = 'http://stash-automation:9998'
API_VERSION = 1
PAGE = 50
MAX_FILES = 20
ACTIONS = ('remove', 'regenerate', 'restore', 'cancel')
FOLDER_VIEWS = ('review', 'kept')
FOLDER_ACTIONS = ('keep', 'show', 'delete')
TIMEOUT = 10
CONFIGURATION = 'query($ids: [ID!]) { configuration { general { apiKey } plugins(include: $ids) } }'


class Problem(Exception):
    def __init__(self, code, detail=''):
        super().__init__(code)
        self.code = code
        self.detail = detail


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def valid_id(value):
    return isinstance(value, str) and value.isascii() and value.isdigit()


def build_request(args):
    """Return a path and a body, or None for no body. The browser cannot choose the path."""
    operation = args.get('operation')
    if operation == 'status':
        return '/v1/status', None
    if operation == 'jobs':
        state, offset = args.get('state'), args.get('offset', 0)
        if isinstance(state, str) and state.replace('_', '').isalpha() and type(offset) is int and offset >= 0:
            return '/v1/jobs?' + urlencode({'state': state, 'limit': PAGE, 'offset': offset}), None
    if operation == 'files':
        ids = args.get('ids')
        if isinstance(ids, list) and 0 < len(ids) <= MAX_FILES and all(map(valid_id, ids)):
            return '/v1/files?' + urlencode([('id', value) for value in ids]), None
    if operation == 'request' and valid_id(args.get('id')) and args.get('action') in ACTIONS:
        return '/v1/requests', {'file_id': args['id'], 'action': args['action']}
    if operation == 'pause' and isinstance(args.get('paused'), bool):
        return '/v1/pause', {'paused': args['paused']}
    if operation == 'retry' and valid_id(args.get('id')):
        return '/v1/retry', {'file_id': args['id']}
    if operation == 'retry_failed':
        return '/v1/retry', {'all_failed': True}
    if operation == 'folders':
        view, offset = args.get('view'), args.get('offset', 0)
        if view in FOLDER_VIEWS and type(offset) is int and offset >= 0:
            return '/v1/folders?' + urlencode({'view': view, 'limit': PAGE, 'offset': offset}), None
    if operation == 'folder' and args.get('action') in FOLDER_ACTIONS:
        body = {name: args.get(name) for name in ('path', 'fingerprint', 'action')}
        skip_wait = args.get('skip_wait', False)
        if all(isinstance(value, str) for value in body.values()) and isinstance(skip_wait, bool):
            return '/v1/folders', {**body, 'skip_wait': True} if skip_wait else body
    raise Problem('bad_request')


def stash_settings(connection):
    """Read the API key and the sidecar address through the session Stash gave this plugin."""
    host = connection.get('Host') or ''
    if host in ('', '0.0.0.0', '::'):
        host = 'localhost'
    elif ':' in host:
        host = f'[{host}]'
    cookie = connection.get('SessionCookie') or {}
    # Stash can use its own certificate, and this request goes back to the Stash that started the script.
    context = ssl._create_unverified_context()
    opener = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler(context=context))
    try:
        request = Request(
            f"{connection.get('Scheme') or 'http'}://{host}:{connection.get('Port')}/graphql",
            json.dumps({'query': CONFIGURATION, 'variables': {'ids': [PLUGIN_ID]}}).encode(),
            {'Content-Type': 'application/json', 'Cookie': f"{cookie.get('Name')}={cookie.get('Value')}"},
        )
        with opener.open(request, timeout=TIMEOUT) as response:
            configuration = json.load(response)['data']['configuration']
        key = configuration['general']['apiKey']
        settings = (configuration.get('plugins') or {}).get(PLUGIN_ID) or {}
    except (OSError, HTTPException, ValueError, KeyError, TypeError) as error:
        raise Problem('stash_error', type(error).__name__) from None
    if not key:
        raise Problem('no_api_key')
    return key, str(settings.get('address') or '').strip().rstrip('/') or DEFAULT_ADDRESS


def error_code(error):
    try:
        return json.load(error)['error']
    except (OSError, ValueError, KeyError, TypeError):
        return ''


def ask_sidecar(address, path, body, key):
    try:
        url = urlsplit(address)
        valid = url.scheme in ('http', 'https') and url.hostname
    except ValueError:
        valid = False
    if not valid:
        raise Problem('unreachable', f'{address} is not a valid address')
    opener = build_opener(ProxyHandler({}), NoRedirect())
    data, headers = None, {'ApiKey': key}
    if body is not None:
        data, headers['Content-Type'] = json.dumps(body).encode(), 'application/json'
    try:
        with opener.open(Request(address + path, data, headers), timeout=TIMEOUT) as response:
            answer = response.read()
    except HTTPError as error:
        code = error_code(error)
        if error.code == 401 or code == 'no_api_key':
            raise Problem('rejected', code) from None
        if error.code == 409 and code:
            raise Problem('refused', code) from None
        if error.code in (404, 405):
            raise Problem('mismatch', 'The sidecar does not know this request') from None
        raise Problem('sidecar_error', f'HTTP {error.code} {code}'.strip()) from None
    except (OSError, HTTPException, ValueError) as error:
        raise Problem('unreachable', f'{address}: {getattr(error, "reason", error)}') from None
    try:
        data = json.loads(answer)
    except ValueError:
        raise Problem('sidecar_error', 'The answer was not valid JSON') from None
    if not isinstance(data, dict):
        raise Problem('sidecar_error', 'The answer was not a JSON object')
    if data.get('api', API_VERSION) != API_VERSION:
        raise Problem('mismatch', f"The sidecar uses API version {data['api']}")
    return data


def main():
    try:
        request = json.load(sys.stdin)
        path, body = build_request(request.get('args') or {})
        key, address = stash_settings(request['server_connection'])
        result = {'ok': True, 'data': ask_sidecar(address, path, body, key)}
    except Problem as problem:
        result = {'ok': False, 'error': problem.code, 'detail': problem.detail}
    print(json.dumps({'output': result}))


if __name__ == '__main__':
    main()
