"""Review folders where only other files stayed behind after their media was removed.

The watcher records these folders in directory_reports. This module lists their files, hides folders
that should stay, and deletes the files of one folder where the operator has allowed it.
"""

import hashlib
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import stat
import threading
from typing import NamedTuple

import directory_cleanup
from subtitle_files import MediaUnavailable


log = logging.getLogger('stash-automation.folders')
ACTIONS = ('keep', 'show', 'delete')
VIEWS = ('review', 'kept')
DEFAULT_WAIT = 3600
MAX_FILES = 50
HISTORY_LIMIT = 500


class Refused(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class FolderChanged(OSError):
    pass


class File(NamedTuple):
    name: str
    size: int
    modified_ns: int
    changed_ns: int
    inode: int


class Folder(NamedTuple):
    files: list
    fingerprint: str
    changed_at: float
    device: int


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS folder_review_kept (
        path TEXT PRIMARY KEY, fingerprint TEXT NOT NULL
    )''')
    # The file names are stored before a deletion starts. removed stays empty if it was interrupted.
    db.execute('''CREATE TABLE IF NOT EXISTS folder_review_history (
        id INTEGER PRIMARY KEY, path TEXT NOT NULL, files TEXT NOT NULL, started_at REAL NOT NULL,
        removed INTEGER, folder_removed INTEGER NOT NULL DEFAULT 0
    )''')


def delete_roots(text, roots):
    """Return the watched directories where the operator allows deletion."""
    allowed = []
    for name in filter(None, text.split(':')):
        if Path(name) in roots:
            allowed.append(Path(name))
        else:
            log.error('AUTOMATION_LEFTOVER_DELETE_ROOTS: %s is not a watched directory; ignoring it', name)
    return tuple(allowed)


def delete_wait(text):
    """Return how many seconds a folder must be unchanged before its files can be deleted."""
    try:
        wait = float(text or DEFAULT_WAIT)
        if 0 <= wait < math.inf:
            return wait
    except ValueError:
        pass
    log.error('AUTOMATION_LEFTOVER_DELETE_WAIT_SECONDS must be 0 or more seconds, not %r; using %d', text, DEFAULT_WAIT)
    return DEFAULT_WAIT


def describe(name, info):
    return File(name, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)


def read(fd, extensions):
    """Read a folder that has only other files. Return None for any other folder."""
    folder = os.fstat(fd)
    files, changed = [], folder.st_ctime
    with os.scandir(fd) as entries:
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError as error:
                raise FolderChanged(f'A file disappeared: {entry.name}') from error
            if not stat.S_ISREG(info.st_mode) or Path(entry.name).suffix.casefold() in extensions:
                return None
            files.append(describe(entry.name, info))
            changed = max(changed, info.st_ctime)
    if not files:
        return None
    files.sort()
    # Device numbers can change with a restart, so they are left out.
    content = [folder.st_ino, *((os.fsencode(file.name), *file[1:]) for file in files)]
    return Folder(files, hashlib.sha256(repr(content).encode()).hexdigest(), changed, folder.st_dev)


def observe(db, path, folder):
    """Show a kept folder again once its files change, and forget one that no longer has leftovers."""
    db.execute('DELETE FROM folder_review_kept WHERE path=? AND fingerprint IS NOT ?',
               (path, folder and folder.fingerprint))


def history(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='folder_review_history'").fetchone() is None:
        return
    for path, files, started_at, removed, folder_removed in db.execute('''
        SELECT path, files, started_at, removed, folder_removed FROM folder_review_history ORDER BY id DESC
    '''):
        yield dict(path=path, files=json.loads(files), started_at=started_at, removed=removed,
                   folder_removed=bool(folder_removed))


class FolderReview:
    def __init__(self, reports, allowed, *, manage, wait=DEFAULT_WAIT):
        self.reports = reports
        self.media = reports.media
        self.allowed = allowed
        self.manage = manage
        self.wait = wait
        self.lock = threading.Lock()

    def counts(self, db):
        total, kept = db.execute('''
            SELECT count(*), count(k.path) FROM directory_reports AS r
            LEFT JOIN folder_review_kept AS k ON k.path=r.path WHERE r.finding='leftovers'
        ''').fetchone()
        return dict(review=total - kept, kept=kept)

    def page(self, db, view, *, limit, offset, now):
        if not self.media.available():
            raise Refused('storage_unavailable')
        counts = self.counts(db)
        rows = db.execute(f'''
            SELECT r.path FROM directory_reports AS r LEFT JOIN folder_review_kept AS k ON k.path=r.path
            WHERE r.finding='leftovers' AND k.path IS {'NOT' if view == 'kept' else ''} NULL
            ORDER BY r.path LIMIT ? OFFSET ?
        ''', (limit, offset)).fetchall()
        records = (self.record(Path(path), view, now) for path, in rows)
        return dict(total=counts[view], counts=counts, folders=[record for record in records if record])

    def record(self, path, view, now):
        try:
            with self.media.directory(path) as fd:
                folder = read(fd, self.reports.extensions)
        except (FileNotFoundError, NotADirectoryError, FolderChanged, MediaUnavailable):
            return None  # The watcher has not caught up with a change yet.
        except OSError as error:
            log.warning('Could not read the folder %s: %s', path, error)
            return dict(path=str(path), files=[], file_count=None, size=None, changed_at=None, fingerprint=None,
                        delete=False, reason='unreadable', delete_after=None)
        if folder is None:
            return None
        reason = self.refusal(path, folder, now)
        return dict(path=str(path), files=[dict(name=file.name, size=file.size) for file in folder.files[:MAX_FILES]],
                    file_count=len(folder.files), size=sum(file.size for file in folder.files),
                    changed_at=folder.changed_at, fingerprint=folder.fingerprint,
                    delete=view == 'review' and reason is None, reason=reason,
                    delete_after=folder.changed_at + self.wait if reason == 'changed_recently' else None)

    def refusal(self, path, folder, now):
        """Say why the files of a folder cannot be deleted now."""
        if not self.manage:
            return 'changes_off'
        # With nested watched directories, the innermost one decides.
        root = max((root for root in self.media.roots if root in path.parents),
                   key=lambda root: len(root.parts), default=None)
        if (root not in self.allowed or path in self.media.roots or path == self.media.sentinel.parent
                or '..' in path.parts or folder.device != root.stat().st_dev):
            return 'location_not_allowed'
        if len(folder.files) > MAX_FILES:
            return 'too_many_files'
        if self.wait and folder.changed_at > now - self.wait:
            return 'changed_recently'
        return None

    def act(self, db, path, fingerprint, action, *, now, skip_wait=False):
        """Carry out a choice made on the plugin page or the command line."""
        if not self.manage:
            raise Refused('changes_off')
        with self.lock:
            row = db.execute('''
                SELECT k.path FROM directory_reports AS r LEFT JOIN folder_review_kept AS k ON k.path=r.path
                WHERE r.path=? AND r.finding='leftovers'
            ''', (path,)).fetchone()
            if row is None or (row[0] is None) == (action == 'show'):
                raise Refused('not_listed')
            if action == 'show':
                with db:
                    db.execute('DELETE FROM folder_review_kept WHERE path=?', (path,))
                return {}
            if not self.media.available():
                raise Refused('storage_unavailable')
            try:
                with self.media.directory(Path(path)) as fd:
                    folder = read(fd, self.reports.extensions)
                    if folder is None or folder.fingerprint != fingerprint:
                        raise Refused('folder_changed')
                    if action == 'keep':
                        with db:
                            db.execute('INSERT INTO folder_review_kept(path, fingerprint) VALUES (?, ?)',
                                       (path, fingerprint))
                        return {}
                    reason = self.refusal(Path(path), folder, now)
                    # The wait is checked last, so skipping it leaves the other limits in place.
                    if reason and not (skip_wait and reason == 'changed_recently'):
                        raise Refused(reason)
                    return self.delete(db, Path(path), fd, folder.files, now)
            except (FileNotFoundError, NotADirectoryError, FolderChanged, MediaUnavailable) as error:
                raise Refused('folder_changed') from error

    def delete(self, db, path, fd, files, now):
        with db:
            entry = db.execute('INSERT INTO folder_review_history(path, files, started_at) VALUES (?, ?, ?)',
                               (str(path), json.dumps([file.name for file in files]), now)).lastrowid
            db.execute('DELETE FROM folder_review_history WHERE id <= ?', (entry - HISTORY_LIMIT,))
        removed, stopped = self.delete_files(path, fd, files)
        folder_removed = False
        if stopped is None:
            try:
                folder_removed = self.reports.remove_empty(
                    path, directory_cleanup.identity(os.fstat(fd)), math.inf)
            except OSError as error:
                log.warning('Kept the folder %s: %s', path, error)
        try:
            with db:
                db.execute('UPDATE folder_review_history SET removed=?, folder_removed=? WHERE id=?',
                           (removed, folder_removed, entry))
                if folder_removed:
                    db.execute('DELETE FROM directory_reports WHERE path=?', (str(path),))
        except sqlite3.Error:
            log.exception('Could not record what was deleted in %s', path)
        log.info('Deleted %d of %d leftover files%s: %s', removed, len(files),
                 ' and their folder' if folder_removed else '', path)
        return dict(removed=removed, total=len(files), folder_removed=folder_removed, stopped=stopped)

    def delete_files(self, path, fd, files):
        """Remove the files one by one. Return how many, and why it stopped early."""
        inodes = set()
        for removed, file in enumerate(files):
            try:
                self.media.check_directory(path, fd)
                current = describe(file.name, os.stat(file.name, dir_fd=fd, follow_symlinks=False))
                if file.inode in inodes:
                    # Removing another link to the same file changed this one's time.
                    current = current._replace(changed_ns=file.changed_ns)
                if current != file:
                    return removed, 'changed'
                os.unlink(file.name, dir_fd=fd)
            except (FileNotFoundError, NotADirectoryError):
                return removed, 'changed'
            except OSError as error:
                log.warning('Could not delete a leftover file in %s: %s', path, error)
                return removed, 'failed'
            inodes.add(file.inode)
        return len(files), None
