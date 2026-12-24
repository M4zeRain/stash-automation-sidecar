"""Keep caption ownership when a downloader renames or moves a video."""

from collections import deque
import logging
import os
from pathlib import Path
import threading
import time

import subtitle_files


log = logging.getLogger(__name__)
MOVE_LIMIT = 4096


class MoveLog:
    """Ordered renames reported by the watcher, held in memory until they settle."""

    def __init__(self, settle_seconds):
        self.settle_seconds = settle_seconds
        self.entries = deque(maxlen=MOVE_LIMIT)
        self.lock = threading.Lock()

    def note(self, source, target, *, directory=False):
        if directory or any(Path(path).suffix.lower() in subtitle_files.VIDEO_EXTENSIONS for path in (source, target)):
            with self.lock:
                self.entries.append((time.monotonic(), source, target))

    def snapshot(self):
        with self.lock:
            return tuple(self.entries)

    def discard(self, cutoff):
        with self.lock:
            while self.entries and self.entries[0][0] <= cutoff:
                self.entries.popleft()

    def affects(self, path):
        return destination(path, self.snapshot())[1] is not None

    def involves(self, path):
        """Whether a remembered rename starts or ends at this path or a folder above it."""
        return any(path == end or path.startswith(end + os.sep)
                   for _, *ends in self.snapshot() for end in ends)


def destination(path, entries):
    """Replay renames in order and return the final path and its last move time."""
    moved_at = None
    for when, source, target in entries:
        if path == source or path.startswith(source + os.sep):
            path = target + path[len(source):]
            moved_at = when
    return path, moved_at


def follow(db, media, moves, *, on_caption_removed=None):
    entries = moves.snapshot()
    if not entries:
        return
    cutoff = time.monotonic() - moves.settle_seconds
    waiting = False
    rows = db.execute(f'SELECT {subtitle_files.OUTPUT_FIELDS} FROM subtitle_outputs WHERE published=1').fetchall()
    for output in (subtitle_files.Output(*row) for row in rows):
        path, moved_at = destination(output.video_path, entries)
        if moved_at is None or path == output.video_path:
            continue
        if moved_at > cutoff:
            waiting = True
            continue
        try:
            # A caption left behind can still have moved with its folder.
            previous = Path(destination(output.caption_path, entries)[0])
            if relocate(db, media, output, Path(path), previous, on_caption_removed):
                log.info('Generated subtitle followed its renamed video: %s', path)
        except OSError as exc:
            if not media.available():
                return
            log.warning('Could not follow renamed video %s: %s', path, exc)
    if not waiting:
        moves.discard(cutoff)


def relocate(db, media, output, video, previous, on_caption_removed):
    """Track an unedited caption beside its renamed video, moving it there if it was left behind."""
    if video.suffix.lower() not in subtitle_files.VIDEO_EXTENSIONS:
        return False
    caption = subtitle_files.caption_path(video, output.caption_language)
    if db.execute('SELECT 1 FROM subtitle_outputs WHERE caption_path=? AND published=0', (str(caption),)).fetchone():
        return False
    with media.directory(video.parent) as fd:
        signature = subtitle_files.signature(fd, video.name)
        if signature is None:
            return False
        if subtitle_files.owned(fd, caption.name, output):
            record(db, output, video, caption, signature)
            return True
        if not previous.parent.is_dir():
            return False
        # The old name can look like a caption of the new video, for example after "video.1080p" became "video".
        ignore = previous.name if previous.parent == video.parent else None
        with media.directory(previous.parent) as previous_fd:
            # A video now using the old name may be a replacement that needs the caption.
            if (Path(output.video_path).name in os.listdir(previous_fd)
                    or not subtitle_files.owned(previous_fd, previous.name, output)
                    or subtitle_files.caption_blocked(fd, video, caption, output.caption_language,
                                                      ignore=ignore, shared_name=True)):
                return False
            media.check_directory(video.parent, fd)
            media.check_directory(previous.parent, previous_fd)
            try:
                os.link(previous.name, caption.name, src_dir_fd=previous_fd, dst_dir_fd=fd, follow_symlinks=False)
            except FileExistsError:
                return False
            os.fsync(fd)
            record(db, output, video, caption, signature)
            os.unlink(previous.name, dir_fd=previous_fd)
            os.fsync(previous_fd)
            if previous.parent != video.parent and on_caption_removed is not None:
                on_caption_removed(previous.parent, os.fstat(previous_fd))
    return True


def record(db, output, video, caption, signature):
    # Renaming changes only ctime, the last field. Other differences mean the content changed.
    if signature.rpartition(':')[0] != output.signature.rpartition(':')[0]:
        signature = output.signature
    # A path can already belong to another followed caption, so match the unique staging name too.
    with db:
        if str(caption) != output.caption_path:
            # The owned file is at this path, so any earlier record for it is stale.
            db.execute('DELETE FROM subtitle_outputs WHERE caption_path=?', (str(caption),))
        db.execute('''
            UPDATE subtitle_outputs SET video_path=?, caption_path=?, signature=?, scan_pending=1,
                checked_at=0, missing_since=NULL
            WHERE caption_path=? AND staging_name=?
        ''', (str(video), str(caption), signature, output.caption_path, output.staging_name))
