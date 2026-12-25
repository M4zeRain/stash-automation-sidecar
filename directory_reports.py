"""Report directories affected by media events, and manage folders with leftover files."""

import argparse
from contextlib import closing
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import stat
import sys
import threading
import time

import directory_cleanup
import folder_review
from subtitle_files import valid_text

log = logging.getLogger(__name__)

REFUSED = {
    'changes_off': 'The sidecar is in dry-run mode. Set AUTOMATION_APPLY=1 first.',
    'storage_unavailable': 'The media storage is not available. Check the media sentinel and the watched directories.',
    'not_listed': 'The folder is not in this list. Run --leftovers or --kept, and use the path shown there.',
    'folder_changed': 'The files changed after they were shown. Run --leftovers again and check them.',
    'location_not_allowed': 'Deleting is not allowed here. Set AUTOMATION_LEFTOVER_DELETE_ROOTS to allow it.',
    'too_many_files': f'The folder has more than {folder_review.MAX_FILES} files. Delete them yourself.',
    'changed_recently': 'Something in the folder changed recently. Try again after the time in delete_after, or add --now.',
}


def initialize(db):
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS directory_reports (
            path TEXT PRIMARY KEY, finding TEXT NOT NULL, observed_at REAL NOT NULL
        )""")
        directory_cleanup.initialize(db)
        folder_review.initialize(db)


class DirectoryReports:
    def __init__(self, media, extensions, settle_seconds):
        self.media = media
        self.extensions = extensions
        self.settle_seconds = settle_seconds
        self.pending = {}
        self.cleaned = {}
        self.lock = threading.Lock()

    def note(self, path, *, media_removed=False, cleanup_identity=None, reset=False):
        if not path:
            return
        path = Path(path)
        if not valid_text(path) or path in self.media.roots or not any(root in path.parents for root in self.media.roots):
            return
        if media_removed:
            try:
                info = path.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    cleanup_identity = directory_cleanup.identity(info)
            except OSError:
                # The event can still be useful for the read-only report.
                pass
        with self.lock:
            _, removed, previous_identity = self.pending.get(path, (0, False, None))
            if reset:
                removed, previous_identity = False, None
            self.pending[path] = (
                time.monotonic(), removed or media_removed, cleanup_identity or previous_identity,
            )

    def recheck_leftovers(self, db):
        """Look again at recorded leftovers, because they can change while the sidecar is stopped."""
        for path, in db.execute("SELECT path FROM directory_reports WHERE finding='leftovers'").fetchall():
            root = next((root for root in self.media.roots if root in Path(path).parents), None)
            # An empty watched directory can be a disk that is not mounted yet. Its folders are not gone.
            if root is not None and os.listdir(root):
                self.note(path)

    def note_owned_caption_removal(self, path, info):
        self.note(path, cleanup_identity=directory_cleanup.identity(info))

    def remove_empty(self, path, expected, cutoff):
        # Register successful removals before the watcher can handle their events.
        with self.lock:
            now = time.monotonic()
            self.cleaned = {path: until for path, until in self.cleaned.items() if until > now}
            removed = directory_cleanup.remove_empty(self.media, path, expected, cutoff)
            if removed:
                self.cleaned[path] = now + self.settle_seconds
            return removed

    def own_removal(self, path):
        with self.lock:
            return self.cleaned.pop(Path(path), 0) > time.monotonic()

    def settle(self, db):
        if not self.pending or not self.media.available():
            return
        cutoff = time.monotonic() - self.settle_seconds
        with self.lock:
            ready = [path for path, (seen, _, _) in self.pending.items() if seen <= cutoff][:64]
            paths = [(path, self.pending.pop(path)) for path in ready]
        for path, (_, removed, cleanup_identity) in paths:
            try:
                self.inspect(db, path, removed, cleanup_identity)
            except (OSError, sqlite3.Error):
                log.debug("Will retry directory report for %s", path, exc_info=True)
                with self.lock:
                    # Retry with the original identity unless a new event superseded it.
                    self.pending.setdefault(path, (time.monotonic(), removed, cleanup_identity))

    def inspect(self, db, path, media_removed, cleanup_identity):
        previous = db.execute("SELECT finding FROM directory_reports WHERE path=?", (str(path),)).fetchone()
        allow_leftovers = media_removed or previous == ('leftovers',)
        try:
            with self.media.directory(path) as fd:
                finding = self.classify(fd, allow_leftovers, self.media.sentinel.parent == path)
                folder = folder_review.read(fd, self.extensions) if finding == 'leftovers' else None
                info = os.fstat(fd)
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
                db.execute(
                    "DELETE FROM directory_cleanup_candidates WHERE path=? OR substr(path,1,length(?))=?",
                    (str(path), prefix, prefix),
                )
                db.execute(
                    "DELETE FROM folder_review_kept WHERE path=? OR substr(path,1,length(?))=?",
                    (str(path), prefix, prefix),
                )
            return
        confirmed_removal = cleanup_identity == directory_cleanup.identity(info)
        with db:
            directory_cleanup.observe(db, str(path), finding, info, confirmed_removal)
            folder_review.observe(db, str(path), folder)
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


def preview_cleanup(db, media, *, now, grace_seconds):
    """Revalidate older watcher findings before reporting cleanup candidates."""
    from subtitle_files import MediaUnavailable

    if not media.available():
        raise OSError("Media sentinel or expected watch root is missing")

    cutoff = now - grace_seconds
    for name, observed_at in db.execute(
        """SELECT path, observed_at FROM directory_reports
        WHERE finding='empty' AND observed_at <= ? ORDER BY path""",
        (cutoff,),
    ):
        path = Path(name)
        if path in media.roots or path == media.sentinel.parent or '..' in path.parts:
            continue
        roots = [root for root in media.roots if root in path.parents]
        if not roots:
            continue
        root = max(roots, key=lambda root: len(root.parts))
        try:
            with media.directory(path) as fd:
                info = os.fstat(fd)
                if info.st_dev != root.stat().st_dev or max(info.st_mtime, info.st_ctime) > cutoff:
                    continue
                with os.scandir(fd) as entries:
                    if next(entries, None) is not None:
                        continue
                media.check_directory(path, fd)
        except (FileNotFoundError, NotADirectoryError, MediaUnavailable):
            if not media.available():
                raise
            continue
        yield path, observed_at


def configured_media():
    from automation import MEDIA_SENTINEL, ROOTS
    from subtitle_files import Media

    return Media(ROOTS, MEDIA_SENTINEL)


def configured_review(media):
    from automation import APPLY, EXTENSIONS, LEFTOVER_DELETE_ROOTS, LEFTOVER_DELETE_WAIT, STABLE

    return folder_review.FolderReview(
        DirectoryReports(media, EXTENSIONS, STABLE),
        folder_review.delete_roots(LEFTOVER_DELETE_ROOTS, media.roots), manage=APPLY,
        wait=folder_review.delete_wait(LEFTOVER_DELETE_WAIT),
    )


def review_folders(db, args):
    """List folders with leftover files, or carry out a choice about one of them."""
    review = configured_review(configured_media())
    now = time.time()

    def folders(view):
        return review.page(db, view, limit=-1, offset=0, now=now)['folders']

    if args.leftovers or args.kept:
        records = folders('review' if args.leftovers else 'kept')
        for record in records:
            print(json.dumps(record))
        if not records:
            # Standard output stays empty for scripts that read the JSON lines.
            print('No folders with leftover files.' if args.leftovers else 'No kept folders.', file=sys.stderr)
        return
    path = str(Path(args.keep or args.show_again or args.delete))
    if args.show_again:
        review.act(db, path, None, 'show', now=now)
        print(json.dumps(dict(path=path, kept=False)))
        return
    fingerprint = args.confirm
    if fingerprint is None:
        record = next((record for record in folders('review') if record['path'] == path), None)
        if record is None:
            raise folder_review.Refused('not_listed')
        if args.delete:
            print(json.dumps(record))
            return
        fingerprint = record['fingerprint']
    if args.keep:
        review.act(db, path, fingerprint, 'keep', now=now)
        print(json.dumps(dict(path=path, kept=True)))
        return
    result = review.act(db, path, fingerprint, 'delete', now=now, skip_wait=args.now)
    print(json.dumps(dict(path=path, **result)))
    if result['stopped']:
        raise SystemExit(f"Stopped after deleting {result['removed']} of {result['total']} files. "
                         'Run --leftovers to see what is left.')


def print_cleanup_queue(db):
    from automation import APPLY, EMPTY_DIRECTORY_CLEANUP

    grace = directory_cleanup.configured_grace()
    initialized = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='directory_cleanup_candidates'"
    ).fetchone() is not None
    print(json.dumps(dict(
        cleanup_enabled=APPLY and EMPTY_DIRECTORY_CLEANUP,
        media_available=configured_media().available(),
        grace_seconds=grace,
        queue_initialized=initialized,
    )))
    if initialized:
        for record in directory_cleanup.queue_status(db, now=time.time(), grace=grace):
            print(json.dumps(record))


def main(argv=None, *, db_path=Path('/config/state.db')):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--audit-empty', action='store_true', help='find existing empty watched subdirectories')
    modes.add_argument('--cleanup-history', action='store_true', help='show recent automatic directory removals')
    modes.add_argument('--cleanup-queue', action='store_true', help='show the automatic cleanup queue')
    modes.add_argument('--deleted-files', action='store_true', help='show leftover files that were deleted')
    modes.add_argument('--leftovers', action='store_true', help='list folders with leftover files, and their files')
    modes.add_argument('--kept', action='store_true', help='list folders hidden with --keep')
    modes.add_argument('--keep', metavar='FOLDER', help='hide a folder until its files change')
    modes.add_argument('--show-again', metavar='FOLDER', help='put a kept folder back in the list')
    modes.add_argument('--delete', metavar='FOLDER', help='preview a folder, or delete its files with --confirm')
    modes.add_argument('--preview-cleanup', action='store_true', help='recheck older empty directory reports')
    parser.add_argument('--grace-seconds', type=float, help='minimum age for a cleanup candidate (default: 3600)')
    parser.add_argument('--confirm', metavar='FINGERPRINT', help='delete the files shown with this fingerprint')
    parser.add_argument('--now', action='store_true', help='delete without waiting until the folder has been unchanged for a while')
    args = parser.parse_args(argv)
    if (args.confirm is not None or args.now) and not args.delete:
        parser.error('--confirm and --now require --delete')
    grace_seconds = directory_cleanup.DEFAULT_GRACE if args.grace_seconds is None else args.grace_seconds
    if args.grace_seconds is not None:
        if not args.preview_cleanup:
            parser.error('--grace-seconds requires --preview-cleanup')
        if not math.isfinite(grace_seconds) or grace_seconds <= 0:
            parser.error('--grace-seconds must be a positive finite number')
    if args.audit_empty:
        try:
            for path in audit_empty(configured_media()):
                print(json.dumps(dict(path=str(path), finding='empty', observed_at=time.time())))
        except OSError as exc:
            raise SystemExit(f'Empty-directory audit incomplete. {exc}') from exc
        return

    review = args.leftovers or args.kept or args.keep or args.show_again or args.delete
    mode = 'rw' if args.keep or args.show_again or args.confirm else 'ro'
    try:
        with closing(sqlite3.connect(f'{db_path.as_uri()}?mode={mode}', uri=True, timeout=5)) as db:
            if args.cleanup_queue:
                print_cleanup_queue(db)
                return
            if args.cleanup_history or args.deleted_files:
                for record in (folder_review if args.deleted_files else directory_cleanup).history(db):
                    print(json.dumps(record))
                return
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='directory_reports'").fetchone() is None:
                print("Directory reporting has not been enabled for this database.")
                return
            if review:
                review_folders(db, args)
                return
            if args.preview_cleanup:
                for path, observed_at in preview_cleanup(
                    db, configured_media(), now=time.time(), grace_seconds=grace_seconds,
                ):
                    print(json.dumps(dict(path=str(path), finding='cleanup_candidate', observed_at=observed_at)))
                return
            for path, finding, observed_at in db.execute(
                "SELECT path, finding, observed_at FROM directory_reports ORDER BY path"
            ):
                print(json.dumps(dict(path=path, finding=finding, observed_at=observed_at)))
    except folder_review.Refused as exc:
        raise SystemExit(REFUSED[exc.code]) from exc
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise SystemExit(f'Could not read directory reports. {exc}') from exc


if __name__ == '__main__':
    main()
