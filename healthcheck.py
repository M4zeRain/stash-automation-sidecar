"""Publish and check local progress for the Docker health check."""

import logging
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
import time


HEARTBEAT_PATH = Path('/tmp/stash-automation-heartbeat')
UPDATE_INTERVAL = 15
MAX_HEARTBEAT_AGE = 600
log = logging.getLogger(__name__)


def clear_heartbeat(path=HEARTBEAT_PATH):
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.exception('Could not clear the health check heartbeat')


class Heartbeat:
    def __init__(self, threads, path=HEARTBEAT_PATH):
        self.threads = threads
        self.path = path
        self.last_written = None

    def record(self):
        if any(not thread.is_alive() for thread in self.threads):
            clear_heartbeat(self.path)
            self.last_written = None
            return

        now = time.monotonic()
        if self.last_written is not None and now - self.last_written < UPDATE_INTERVAL:
            return

        temporary = None
        try:
            with NamedTemporaryFile(mode='w', dir=self.path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(str(now))
            os.replace(temporary, self.path)
        except OSError:
            log.exception('Could not update the health check heartbeat')
            if temporary is not None:
                clear_heartbeat(temporary)
        else:
            self.last_written = now


def health_error(path=HEARTBEAT_PATH):
    try:
        heartbeat = float(path.read_text())
    except FileNotFoundError:
        return 'Sidecar heartbeat is missing'
    except (OSError, ValueError):
        return 'Sidecar heartbeat is unreadable'
    if not 0 <= time.monotonic() - heartbeat < MAX_HEARTBEAT_AGE:
        return 'Sidecar heartbeat is stale or invalid'
    return None


if __name__ == '__main__':
    sys.exit(health_error())
