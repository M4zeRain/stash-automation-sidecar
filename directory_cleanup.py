"""Remove eligible empty directories observed after media removal."""

import logging
import math
import os
from pathlib import Path
import stat

from subtitle_files import MediaUnavailable

log = logging.getLogger(__name__)
DEFAULT_GRACE = 3600
HISTORY_LIMIT = 500


def grace_seconds(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError('AUTOMATION_EMPTY_DIRECTORY_GRACE_SECONDS must be a positive finite number')
    return seconds


def configured_grace():
    return grace_seconds(os.getenv('AUTOMATION_EMPTY_DIRECTORY_GRACE_SECONDS', str(DEFAULT_GRACE)))


def queue_status(db, *, now, grace):
    """Report when each queued directory can next be checked."""
    for name, observed, retry_at in db.execute("""
        SELECT c.path, r.observed_at, c.retry_at
        FROM directory_cleanup_candidates AS c JOIN directory_reports AS r ON r.path=c.path
        WHERE r.finding='empty'
        ORDER BY max(r.observed_at + ?, c.retry_at), c.path
    """, (grace,)):
        if retry_at > now:
            state = 'waiting_for_retry'
        elif observed > now - grace:
            state = 'waiting_for_grace'
        else:
            state = 'ready_for_check'
        yield dict(path=name, state=state, observed_at=observed, next_check_at=max(observed + grace, retry_at))


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS directory_cleanup_candidates (
        path TEXT PRIMARY KEY, device TEXT NOT NULL, inode TEXT NOT NULL,
        modified_ns TEXT NOT NULL, changed_ns TEXT NOT NULL, retry_at REAL NOT NULL DEFAULT 0
    )""")

    db.execute("""CREATE TABLE IF NOT EXISTS directory_cleanup_history (
        id INTEGER PRIMARY KEY, path TEXT NOT NULL, removed_at REAL NOT NULL
    )""")


def record_removal(db, path, now):
    db.execute("INSERT INTO directory_cleanup_history(path,removed_at) VALUES(?,?)", (path, now))
    db.execute("""
        DELETE FROM directory_cleanup_history WHERE id <= (
            SELECT id FROM directory_cleanup_history ORDER BY id DESC LIMIT 1 OFFSET ?
        )
    """, (HISTORY_LIMIT,))


def history(db):
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='directory_cleanup_history'"
    ).fetchone() is None:
        return
    for path, removed_at in db.execute("SELECT path,removed_at FROM directory_cleanup_history ORDER BY id DESC"):
        yield dict(path=path, removed_at=removed_at)


def identity(info):
    return tuple(str(value) for value in (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns))


def observe(db, path, finding, info, media_removed):
    if finding == 'empty' and media_removed:
        db.execute("""
            INSERT INTO directory_cleanup_candidates(path,device,inode,modified_ns,changed_ns)
                VALUES(?,?,?,?,?)
            ON CONFLICT(path) DO UPDATE SET device=excluded.device, inode=excluded.inode,
                modified_ns=excluded.modified_ns, changed_ns=excluded.changed_ns, retry_at=0
        """, (path, *identity(info)))
    elif finding == 'empty':
        # Keep evidence only while the same empty directory remains unchanged.
        db.execute("""
            DELETE FROM directory_cleanup_candidates WHERE path=?
            AND (device,inode,modified_ns,changed_ns) != (?,?,?,?)
        """, (path, *identity(info)))
    else:
        db.execute("DELETE FROM directory_cleanup_candidates WHERE path=?", (path,))


def remove_empty(media, path, expected, cutoff):
    roots = [root for root in media.roots if root in path.parents]
    if not roots or path in media.roots or path == media.sentinel.parent or '..' in path.parts:
        return False
    root = max(roots, key=lambda root: len(root.parts))
    with media.directory(path.parent) as parent_fd:
        info = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if (not stat.S_ISDIR(info.st_mode) or info.st_dev != root.stat().st_dev
                or identity(info) != expected or max(info.st_mtime, info.st_ctime) > cutoff):
            return False
        with media.directory(path) as child_fd:
            if not os.path.samestat(info, os.fstat(child_fd)):
                return False
            media.check_directory(path.parent, parent_fd)
            current = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
            if identity(current) != expected:
                return False
            os.rmdir(path.name, dir_fd=parent_fd)
    return True


def clean_due(db, media, remove, *, now, grace):
    if not media.available():
        return
    cutoff = now - grace
    rows = db.execute("""
        SELECT c.path, c.device, c.inode, c.modified_ns, c.changed_ns
        FROM directory_cleanup_candidates AS c JOIN directory_reports AS r ON r.path=c.path
        WHERE r.finding='empty' AND r.observed_at<=? AND c.retry_at<=?
        ORDER BY r.observed_at, c.path LIMIT 32
    """, (cutoff, now)).fetchall()
    for name, *expected in rows:
        try:
            removed = remove(Path(name), tuple(expected), cutoff)
        except (FileNotFoundError, NotADirectoryError):
            if not media.available():
                return
            removed = False
        except MediaUnavailable:
            if not media.available():
                return
            removed = False
        except OSError as exc:
            with db:
                db.execute("UPDATE directory_cleanup_candidates SET retry_at=? WHERE path=?", (now + 3600, name))
            log.warning('Empty directory cleanup deferred for %s: %s', name, exc)
            continue
        if removed:
            log.info('Removed empty directory after media removal: %s', name)
        with db:
            db.execute("DELETE FROM directory_cleanup_candidates WHERE path=?", (name,))
            if removed:
                db.execute("DELETE FROM directory_reports WHERE path=?", (name,))
                record_removal(db, name, now)
