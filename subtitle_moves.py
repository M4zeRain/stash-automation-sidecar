"""Keep caption ownership when a downloader renames or moves a video."""

from collections import deque
import logging
import os
from pathlib import Path
import stat
import threading
import time
from typing import NamedTuple

import subtitle_files


log = logging.getLogger(__name__)
MOVE_LIMIT = 4096


class Found(NamedTuple):
    """Where a search found a caption's video and the caption itself."""
    since: float
    old_video: str
    video: str
    caption: str


class MoveLog:
    """Ordered renames reported by the watcher, and videos found by a search. Both are held until they settle."""

    def __init__(self, settle_seconds):
        self.settle_seconds = settle_seconds
        self.entries = deque(maxlen=MOVE_LIMIT)
        self.lock = threading.Lock()
        self.found = {}  # By the caption's staging name. Only the subtitle worker uses it.

    def note(self, source, target, *, directory=False):
        if not subtitle_files.valid_text(target):
            return  # Its new path cannot be stored.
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
        self.found = {name: found for name, found in self.found.items() if found.since > cutoff}

    def locate(self, output):
        """Return where the video and its caption are now, and when the video last moved."""
        entries = self.snapshot()
        found = self.found.get(output.staging_name)
        if found is None:
            video, moved_at = destination(output.video_path, entries)
            return video, destination(output.caption_path, entries)[0], moved_at
        later = [entry for entry in entries if entry[0] >= found.since]
        video, moved_at = destination(found.video, later)
        return video, destination(found.caption, later)[0], moved_at or found.since

    def affects(self, path):
        return (destination(path, self.snapshot())[1] is not None
                or any(found.old_video == path for found in self.found.values()))

    def involves(self, path):
        """Whether a remembered rename starts or ends at this path or a folder above it."""
        ends = [end for _, *pair in self.snapshot() for end in pair]
        ends += [end for found in self.found.values() for end in (found.old_video, found.video)]
        return any(path == end or path.startswith(end + os.sep) for end in ends)

    def awaits_caption(self, path):
        """Whether a search found this video, but its caption has not had time to follow."""
        cutoff = time.monotonic() - self.settle_seconds
        return any(found.video == path and found.since > cutoff for found in self.found.values())

    def took_name(self, path):
        """Whether the file that has this name now got it through a remembered rename."""
        taken = any(found.video == path for found in self.found.values())
        for _, source, target in self.snapshot():
            if path == source or path.startswith(source + os.sep):
                taken = False
            if path == target or path.startswith(target + os.sep):
                taken = True
        return taken


def destination(path, entries):
    """Replay renames in order and return the final path and its last move time."""
    moved_at = None
    for when, source, target in entries:
        if path == source or path.startswith(source + os.sep):
            path = target + path[len(source):]
            moved_at = when
    return path, moved_at


def published(db):
    rows = db.execute(f'SELECT {subtitle_files.OUTPUT_FIELDS} FROM subtitle_outputs WHERE published=1').fetchall()
    return [subtitle_files.Output(*row) for row in rows]


def identity(signature):
    """Device, inode, size, and modification time, which a rename does not change."""
    return signature.rpartition(':')[0]


def look(path):
    """Return the identity of a regular file, or None."""
    try:
        found = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return identity(subtitle_files.file_signature(found)) if stat.S_ISREG(found.st_mode) else None


def search(roots):
    """Map identities to the videos that have them, and devices and inodes to SRTs."""
    videos, captions = {}, {}
    for root in roots:
        for folder, _, names in os.walk(root):
            for path in (os.path.join(folder, name) for name in names):
                suffix = os.path.splitext(path)[1].lower()
                if (suffix not in subtitle_files.VIDEO_EXTENSIONS and suffix != '.srt'
                        or not subtitle_files.valid_text(path)):
                    continue
                found = look(path)
                if found and suffix == '.srt':
                    captions.setdefault(tuple(found.split(':')[:2]), []).append(path)
                elif found:
                    videos.setdefault(found, []).append(path)
    return videos, captions


def recover(db, media, moves):
    """Find videos that were renamed while nobody watched. Search only if one is not where it should be."""
    lost = [output for output in published(db) if look(moves.locate(output)[0]) != identity(output.signature)]
    if not lost:
        return
    since = time.monotonic()
    videos, captions = search(media.roots)
    for output in lost:
        video = videos.get(identity(output.signature), [])
        if len(video) != 1:  # It was deleted or replaced, or hard links make its new name uncertain.
            continue
        caption = captions.get((output.device, output.inode), [])
        moves.found[output.staging_name] = Found(
            since, output.video_path, video[0], caption[0] if len(caption) == 1 else output.caption_path)
        log.info('Found a video that was renamed while the sidecar was not watching: %s', video[0])


def in_order(renames):
    """Order caption renames so that each new name is free when it is needed. Swapped names come last."""
    ordered, remaining = [], dict(renames)
    while remaining:
        free = [source for source, target in remaining.items() if source == target or target not in remaining]
        ordered += free or remaining
        remaining = {source: target for source, target in remaining.items() if free and source not in free}
    return ordered


def follow(db, media, moves, *, on_caption_removed=None):
    if not moves.snapshot() and not moves.found:
        return
    cutoff = time.monotonic() - moves.settle_seconds
    waiting = False
    settled = {}
    for output in published(db):
        path, previous, moved_at = moves.locate(output)
        if moved_at is None or path == output.video_path:
            continue
        if moved_at > cutoff:
            waiting = True
            continue
        settled[output.caption_path] = output, Path(path), Path(previous)
    names = {name: str(subtitle_files.caption_path(video, output.caption_language))
             for name, (output, video, _) in settled.items()}
    for name in in_order(names):
        output, video, previous = settled[name]
        try:
            # A caption left behind can still have moved with its folder.
            if relocate(db, media, output, video, previous, moves, on_caption_removed):
                log.info('Generated subtitle followed its renamed video: %s', video)
        except OSError as exc:
            if not media.available():
                return
            log.warning('Could not follow renamed video %s: %s', video, exc)
    if not waiting:
        moves.discard(cutoff)


def relocate(db, media, output, video, previous, moves, on_caption_removed):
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
            # A new file with the old name may be a replacement that needs the caption. A renamed one is not.
            if ((Path(output.video_path).name in os.listdir(previous_fd) and not moves.took_name(output.video_path))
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
