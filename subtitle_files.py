"""Read media and manage only SRTs published by the subtitle worker."""

from contextlib import contextmanager
import errno
from hashlib import sha256
import logging
import os
from pathlib import Path
import stat
from typing import NamedTuple
from uuid import uuid4

from subtitle_tracks import sidecar_language


log = logging.getLogger(__name__)
CAPTION_EXTENSIONS = {'.srt', '.vtt', '.ass', '.ssa', '.sub', '.idx', '.sup', '.smi', '.ttml'}
VIDEO_EXTENSIONS = {'.mp4', '.mkv', '.avi', '.mov', '.wmv', '.webm', '.m4v', '.mpg', '.mpeg', '.ts', '.flv'}


class MediaUnavailable(OSError):
    pass


def valid_text(path):
    """Linux allows names that are not valid text, but SQLite and JSON cannot hold them."""
    try:
        str(path).encode()
    except UnicodeEncodeError:
        return False
    return True


def resolve(path):
    try:
        return path.resolve(strict=True)
    except RuntimeError as error:  # Python 3.12 raises this for a symlink loop.
        raise MediaUnavailable(f'Media directory is a symlink loop: {path}') from error


class Output(NamedTuple):
    caption_path: str
    video_path: str
    signature: str
    staging_name: str
    device: str
    inode: str
    mtime: str
    digest: str
    caption_language: str | None = None


OUTPUT_FIELDS = ', '.join(Output._fields)


class Media:
    def __init__(self, roots, sentinel):
        self.roots = roots
        self.sentinel = sentinel

    def available(self):
        return self.sentinel.is_file() and all(root.is_dir() for root in self.roots)

    @contextmanager
    def directory(self, parent):
        if not self.available() or not any(parent == root or root in parent.parents for root in self.roots):
            raise MediaUnavailable(f'Media directory outside available watched volumes: {parent}')
        if resolve(parent) != parent:
            raise MediaUnavailable(f'Media directory contains a symlink: {parent}')
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self.check_directory(parent, fd)
            yield fd
        finally:
            os.close(fd)

    def check_directory(self, parent, fd):
        if (not self.available() or resolve(parent) != parent
                or not os.path.samestat(parent.stat(), os.fstat(fd))):
            raise MediaUnavailable(f'Media volume or directory changed: {parent}')


def signature(fd, name):
    try:
        source = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(source.st_mode) or not source.st_size:
        raise MediaUnavailable(f'Media is not a nonempty regular file: {name}')

    return file_signature(source)


def file_signature(source):
    return ':'.join(str(value) for value in (
        source.st_dev, source.st_ino, source.st_size, source.st_mtime_ns, source.st_ctime_ns,
    ))


@contextmanager
def source_file(fd, name, expected_signature):
    source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        if file_signature(os.fstat(source)) != expected_signature:
            raise MediaUnavailable(f'Media changed before opening: {name}')
        yield source
    finally:
        os.close(source)


def existing_caption(fd, video, *, ignore=None):
    stem = video.stem.casefold()
    entries = [Path(name) for name in os.listdir(fd) if name != ignore]
    longer_stems = {entry.stem.casefold() for entry in entries if entry.suffix.casefold() in VIDEO_EXTENSIONS
                    and entry.stem.casefold().startswith(stem + '.')}
    for candidate in entries:
        caption_stem = candidate.stem.casefold()
        if candidate.suffix.casefold() in CAPTION_EXTENSIONS and (
            caption_stem == stem or caption_stem.startswith(stem + '.')
        ) and not any(caption_stem == other or caption_stem.startswith(other + '.') for other in longer_stems):
            return True
    return False


def present_languages(fd, video, *, ignore=None):
    languages = set()
    for name in os.listdir(fd):
        language = sidecar_language(video, name)
        if language is None or name == ignore:
            continue
        try:
            entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(entry.st_mode) and entry.st_size:
            languages.add(language)
    return languages


def ambiguous_video_stem(fd, video):
    stem = video.stem.casefold()
    return any(
        entry.name != video.name and entry.suffix.casefold() in VIDEO_EXTENSIONS
        and (entry.stem.casefold() == stem or entry.stem.casefold().startswith(stem + '.'))
        for entry in map(Path, os.listdir(fd))
    )


def caption_blocked(fd, video, caption, language, *, ignore=None, shared_name=False):
    """With shared_name, a similarly named video beside this one does not matter."""
    if language is None:
        return existing_caption(fd, video, ignore=ignore)
    if sidecar_language(video, caption.name) != language or (not shared_name and ambiguous_video_stem(fd, video)):
        return True
    return any(name.casefold() == caption.name.casefold() or sidecar_language(video, name) == language
               for name in os.listdir(fd) if name != ignore)


def caption_path(video, language):
    suffix = 'en' if language is None else language
    return video.with_suffix(f'.{suffix}.srt' if suffix else '.srt')


def owned(fd, name, output):
    try:
        file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return False
    except OSError:
        return False
    with os.fdopen(file_fd, 'rb') as stream:
        actual = os.fstat(stream.fileno())
        if not same_output(actual, output) or str(actual.st_mtime_ns) != output.mtime:
            return False
        return sha256(stream.read(4 * 1024 * 1024 + 1)).hexdigest() == output.digest


def same_output(actual, output):
    return stat.S_ISREG(actual.st_mode) and str(actual.st_dev) == output.device and str(actual.st_ino) == output.inode


def prepare(media, fd, video, expected_signature, payload, *, language=None, **options):
    """Describe a caption that can be staged now, or return None. The options are for caption_blocked()."""
    media.check_directory(video.parent, fd)
    target = caption_path(video, language)
    if (signature(fd, video.name) != expected_signature
            or caption_blocked(fd, video, target, language, **options)):
        return None
    staging_name = f'.stash-subtitle-{uuid4().hex}.tmp'
    return Output(str(target), str(video), expected_signature, staging_name, '', '', '', sha256(payload).hexdigest(),
                  language)


def insert_staged(db, output, payload):
    """Record the caption for publication in the caller's transaction, unless another one is staged there."""
    return db.execute(f'''
        INSERT OR REPLACE INTO subtitle_outputs({OUTPUT_FIELDS}, payload)
        SELECT ?,?,?,?,?,?,?,?,?,?
        WHERE NOT EXISTS (SELECT 1 FROM subtitle_outputs WHERE caption_path=? AND published=0)
    ''', (*output, payload, output.caption_path)).rowcount == 1


def stage(db, media, fd, video, expected_signature, payload, *, language=None):
    output = prepare(media, fd, video, expected_signature, payload, language=language)
    if output is None:
        return None
    with db:
        return output if insert_staged(db, output, payload) else None


def materialize(db, fd, output):
    payload, = db.execute('SELECT payload FROM subtitle_outputs WHERE caption_path=?', (output.caption_path,)).fetchone()
    flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        stage_fd = os.open(output.staging_name, flags | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=fd)
        created = True
    except FileExistsError:
        stage_fd = os.open(output.staging_name, flags, dir_fd=fd)
        created = False
    with os.fdopen(stage_fd, 'wb') as stream:
        actual = os.fstat(stream.fileno())
        # A reserved name can exist before its inode is recorded if the worker crashed at open().
        recoverable = not output.inode and stat.S_ISREG(actual.st_mode) and actual.st_nlink == 1 and actual.st_uid == os.geteuid()
        if not created and (actual.st_nlink != 1 or not (same_output(actual, output) or recoverable)):
            raise MediaUnavailable(f'Subtitle staging file changed: {output.staging_name}')
        output = output._replace(device=str(actual.st_dev), inode=str(actual.st_ino))
        with db:
            db.execute('UPDATE subtitle_outputs SET device=?, inode=? WHERE caption_path=?',
                       (output.device, output.inode, output.caption_path))
        stream.truncate(0)
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
        output = output._replace(mtime=str(os.fstat(stream.fileno()).st_mtime_ns))
    os.fsync(fd)
    with db:
        db.execute('UPDATE subtitle_outputs SET mtime=? WHERE caption_path=?', (output.mtime, output.caption_path))
    return output


def publish(db, media, output):
    """Publish or recover the output without replacing any directory entry."""
    video = Path(output.video_path)
    caption = Path(output.caption_path)
    with media.directory(video.parent) as fd:
        published = owned(fd, caption.name, output)

        def possible():
            # Whether a similar video name matters was decided before staging.
            return (signature(fd, video.name) == output.signature
                    and not caption_blocked(fd, video, caption, output.caption_language, shared_name=True))

        if not published and possible():
            media.check_directory(video.parent, fd)
            if not owned(fd, output.staging_name, output):
                output = materialize(db, fd, output)
            media.check_directory(video.parent, fd)
            try:
                if possible():
                    os.link(output.staging_name, caption.name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            except FileExistsError:
                pass
            published = owned(fd, caption.name, output)
        try:
            staging_stat = os.stat(output.staging_name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            staging_stat = None
        if staging_stat and same_output(staging_stat, output):
            media.check_directory(video.parent, fd)
            os.unlink(output.staging_name, dir_fd=fd)
            os.fsync(fd)
        with db:
            if published:
                db.execute('UPDATE subtitle_outputs SET published=1, scan_pending=1, payload=NULL WHERE caption_path=?',
                           (str(caption),))
            else:
                db.execute('DELETE FROM subtitle_outputs WHERE caption_path=? AND published=0', (str(caption),))
    return published


def mark_cleanup_due(db, path, *, directory=False):
    with db:
        if directory:
            prefix = path.rstrip('/') + '/'
            db.execute('UPDATE subtitle_outputs SET checked_at=0 WHERE substr(video_path, 1, ?)=?', (len(prefix), prefix))
        else:
            db.execute('UPDATE subtitle_outputs SET checked_at=0 WHERE video_path=?', (path,))


def cleanup(db, media, output, missing_since, *, now, grace, remove_empty_directory=False,
            on_caption_removed=None):
    """Remove an owned, unedited SRT after its video has been missing through the grace period."""
    video = Path(output.video_path)
    caption = Path(output.caption_path)
    remove_record = False
    try:
        with media.directory(video.parent) as fd:
            entries = os.listdir(fd)
            if caption.name not in entries:
                # Check twice because a rename event may still be on its way.
                remove_record = missing_since is not None
                missing_since = now
            elif video.name in entries:
                missing_since = None
            elif missing_since is None:
                missing_since = now
            elif now - missing_since >= grace and owned(fd, caption.name, output):
                media.check_directory(video.parent, fd)
                if video.name in os.listdir(fd):
                    missing_since = None
                elif owned(fd, caption.name, output):
                    os.unlink(caption.name, dir_fd=fd)
                    remove_record = True
                    log.info('Removed generated subtitle: %s', caption)
                    if on_caption_removed is not None:
                        on_caption_removed(video.parent, os.fstat(fd))
                    if remove_empty_directory and video.parent not in media.roots:
                        try:
                            with media.directory(video.parent.parent) as grandparent:
                                media.check_directory(video.parent, fd)
                                os.rmdir(video.parent.name, dir_fd=grandparent)
                        except OSError as exc:
                            if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                                log.info('Kept subtitle directory because other entries remain: %s', video.parent)
                            else:
                                log.warning('Could not remove subtitle directory %s: %s', video.parent, exc)
                        else:
                            log.info('Removed empty subtitle directory: %s', video.parent)
    except FileNotFoundError:
        if not media.available():
            raise MediaUnavailable('Media volume disappeared during subtitle cleanup')
        remove_record = remove_record or missing_since is not None
        missing_since = now

    with db:
        if remove_record:
            db.execute('DELETE FROM subtitle_outputs WHERE caption_path=?', (str(caption),))
        else:
            db.execute('UPDATE subtitle_outputs SET checked_at=?, missing_since=? WHERE caption_path=?',
                       (now, missing_since, str(caption)))
    return remove_record
