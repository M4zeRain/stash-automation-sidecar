"""Report directories affected by media events without changing their contents."""

import argparse
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time

log = logging.getLogger(__name__)


def initialize(db):
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS directory_reports (
            path TEXT PRIMARY KEY, finding TEXT NOT NULL, observed_at REAL NOT NULL
        )""")


class DirectoryReports:
    def __init__(self, media, extensions, settle_seconds):
        self.media = media
        self.extensions = extensions
        self.settle_seconds = settle_seconds
        self.pending = {}
        self.lock = threading.Lock()

    def note(self, path, *, media_removed=False):
        if not path:
            return
        path = Path(path)
        if path in self.media.roots or not any(root in path.parents for root in self.media.roots):
            return
        with self.lock:
            _, removed = self.pending.get(path, (0, False))
            self.pending[path] = (time.monotonic(), removed or media_removed)

    def settle(self, db):
        if not self.pending or not self.media.available():
            return
        cutoff = time.monotonic() - self.settle_seconds
        with self.lock:
            ready = [path for path, (seen, _) in self.pending.items() if seen <= cutoff][:64]
            paths = [(path, self.pending.pop(path)[1]) for path in ready]
        for path, removed in paths:
            try:
                self.inspect(db, path, removed)
            except (OSError, sqlite3.Error):
                log.debug("Will retry directory report for %s", path, exc_info=True)
                self.note(path, media_removed=removed)

    def inspect(self, db, path, media_removed):
        previous = db.execute("SELECT finding FROM directory_reports WHERE path=?", (str(path),)).fetchone()
        allow_leftovers = media_removed or previous == ('leftovers',)
        try:
            with self.media.directory(path) as fd:
                finding = self.classify(fd, allow_leftovers, self.media.sentinel.parent == path)
                self.media.check_directory(path, fd)
        except (FileNotFoundError, NotADirectoryError):
            if not self.media.available():
                raise
            # A directory move or deletion also invalidates observations below it.
            prefix = str(path) + os.sep
            with db:
                db.execute(
                    "DELETE FROM directory_reports WHERE path=? OR substr(path,1,length(?))=?",
                    (str(path), prefix, prefix),
                )
            return
        with db:
            if finding is None:
                db.execute("DELETE FROM directory_reports WHERE path=?", (str(path),))
            else:
                db.execute(
                    """INSERT INTO directory_reports(path,finding,observed_at) VALUES(?,?,?)
                    ON CONFLICT(path) DO UPDATE SET finding=excluded.finding, observed_at=excluded.observed_at""",
                    (str(path), finding, time.time()),
                )

    def classify(self, fd, allow_leftovers, contains_sentinel):
        # A sentinel may sit below the watched root. Its directory is protected.
        if contains_sentinel:
            return None
        found = False
        with os.scandir(fd) as entries:
            for entry in entries:
                found = True
                if (not allow_leftovers or Path(entry.name).suffix.casefold() in self.extensions
                        or not entry.is_file(follow_symlinks=False)):
                    return None
        return 'leftovers' if found else 'empty'


def audit_empty(media):
    """Find currently empty subdirectories without touching the event report."""
    if not media.available():
        raise OSError("Media sentinel or expected watch root is missing")

    def walk_error(error):
        # A download directory may be moved or removed during the walk.
        if not isinstance(error, (FileNotFoundError, NotADirectoryError)):
            raise error

    for root in media.roots:
        with media.directory(root) as root_fd:
            device = os.fstat(root_fd).st_dev
            for relative, children, files, fd in os.fwalk(
                '.', topdown=True, onerror=walk_error, follow_symlinks=False, dir_fd=root_fd,
            ):
                media.check_directory(root, root_fd)
                if os.fstat(fd).st_dev != device:
                    children.clear()
                    continue
                path = root / relative
                if path != root and not children and not files and path != media.sentinel.parent:
                    yield path

                same_volume = []
                for child in children:
                    if path / child in media.roots:
                        continue
                    try:
                        info = os.stat(child, dir_fd=fd, follow_symlinks=False)
                    except OSError as error:
                        walk_error(error)
                        continue
                    if stat.S_ISDIR(info.st_mode) and info.st_dev == device:
                        same_volume.append(child)
                children[:] = sorted(same_volume)
            media.check_directory(root, root_fd)


def main(argv=None, *, db_path=Path('/config/state.db')):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audit-empty', action='store_true', help='find existing empty watched subdirectories')
    args = parser.parse_args(argv)
    if args.audit_empty:
        # Use the same roots and sentinel as the watcher.
        from automation import MEDIA_SENTINEL, ROOTS
        from subtitle_files import Media

        try:
            for path in audit_empty(Media(ROOTS, MEDIA_SENTINEL)):
                print(json.dumps(dict(path=str(path), finding='empty', observed_at=time.time())))
        except OSError as exc:
            raise SystemExit(f'Empty-directory audit incomplete. {exc}') from exc
        return


    try:
        with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='directory_reports'").fetchone() is None:
                print("Directory reporting has not been enabled for this database.")
                return
            for path, finding, observed_at in db.execute(
                "SELECT path, finding, observed_at FROM directory_reports ORDER BY path"
            ):
                print(json.dumps(dict(path=path, finding=finding, observed_at=observed_at)))
    except sqlite3.Error as exc:
        raise SystemExit(f'Could not read directory reports. {exc}') from exc


if __name__ == '__main__':
    main()
