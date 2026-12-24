"""Replace or remove selected generated captions, and restore the saved copies.

The old caption is committed to the state database before its file is removed.
Captions that were edited or came from elsewhere are never touched.
"""

from hashlib import sha256
import os
from pathlib import Path
import subprocess
from typing import NamedTuple

from stash_tasks import queue
import subgen_client
import subtitle_files
import subtitle_queue
from subtitle_requeue import backup_state, require_quiet


ELIGIBLE = 'eligible'


class CaptionInTheWay(Exception):
    pass


class RequestWithdrawn(Exception):
    """The plugin's request was cancelled or replaced before it was carried out."""


class Target(NamedTuple):
    video: Path
    signature: str
    output: subtitle_files.Output | None
    payload: bytes | None = None


def video_identity(signature):
    """Size and modification time, which stay the same when a video is renamed or moved."""
    return ':'.join(signature.split(':')[2:4])


def generated_output(db, video):
    row = db.execute(f'''
        SELECT {subtitle_files.OUTPUT_FIELDS} FROM subtitle_outputs
        WHERE caption_path=? AND video_path=? AND published=1
    ''', (str(subtitle_files.caption_path(video, 'en')), str(video))).fetchone()
    return subtitle_files.Output(*row) if row else None


def present(fd, output):
    return Path(output.caption_path).name in os.listdir(fd)


def removable(db, fd, file_id, output, *, requested):
    """The caption is unedited, or an interrupted request has saved a copy and deleted the file already."""
    if present(fd, output):
        return subtitle_files.owned(fd, Path(output.caption_path).name, output)
    return requested and db.execute('SELECT 1 FROM subtitle_saved WHERE file_id=? AND digest=?',
                      (file_id, output.digest)).fetchone() is not None


def regenerate_target(db, fd, policy, file_id, video, *, requested=False):
    signature = subtitle_files.signature(fd, video.name)
    if signature is None:
        return 'media_unavailable', None
    output = generated_output(db, video)
    if output is None:
        return 'no_generated_caption', None
    caption = Path(output.caption_path)
    if not removable(db, fd, file_id, output, requested=requested):
        return 'caption_edited_or_missing', None
    # Any caption that satisfies the worker would stop it from generating a new one.
    if policy is None:
        satisfied = subtitle_files.existing_caption(fd, video, ignore=caption.name)
    else:
        satisfied = not policy.missing(subtitle_files.present_languages(fd, video, ignore=caption.name))
    if satisfied or subtitle_files.caption_blocked(fd, video, caption, 'en', ignore=caption.name):
        return 'other_caption_present', None
    return ELIGIBLE, Target(video, signature, output)


def restored_language(fd, video):
    """A similarly named video does not block the worker's default check, so it must not block a restore either."""
    return None if subtitle_files.ambiguous_video_stem(fd, video) else 'en'


def restore_target(db, fd, file_id, video):
    signature = subtitle_files.signature(fd, video.name)
    if signature is None:
        return 'media_unavailable', None
    caption = subtitle_files.caption_path(video, 'en')
    output = generated_output(db, video)
    if output is not None and not subtitle_files.owned(fd, caption.name, output):
        output = None
    saved = db.execute('''
        SELECT payload, video_identity FROM subtitle_saved WHERE file_id=? AND digest != ? ORDER BY rowid DESC LIMIT 1
    ''', (file_id, output.digest if output else '')).fetchone()
    if saved is None:
        return 'no_saved_caption', None
    payload, identity = saved
    if identity != video_identity(signature):
        return 'video_changed', None
    if subtitle_files.caption_blocked(fd, video, caption, restored_language(fd, video),
                                      ignore=caption.name if output else None):
        return 'other_caption_present', None
    return ELIGIBLE, Target(video, signature, output, payload)


def listed_job(db, file_id):
    return db.execute('SELECT path, status, backfill FROM subtitle_jobs WHERE file_id=? AND listed=1',
                      (file_id,)).fetchone()


def save(db, file_id, payload, signature):
    """Keep one copy of each distinct caption. Saving it again makes it the newest."""
    with db:
        db.execute('INSERT OR REPLACE INTO subtitle_saved(file_id, digest, payload, video_identity) VALUES (?, ?, ?, ?)',
                   (file_id, sha256(payload).hexdigest(), payload, video_identity(signature)))


def read_caption(fd, output):
    caption = os.open(Path(output.caption_path).name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(caption, 'rb') as stream:
        payload = stream.read(4 * 1024 * 1024 + 1)
    if sha256(payload).hexdigest() != output.digest:
        raise subtitle_files.MediaUnavailable('Generated caption changed while it was being saved')
    return payload


def save_current(db, fd, file_id, target):
    """Save the caption before it is removed. An interrupted change can have done both already."""
    if present(fd, target.output):
        save(db, file_id, read_caption(fd, target.output), target.signature)


def begin(db, file_id, action, requested_at):
    """Start the transaction for one change, and end the plugin's request in it.

    That way a restart cannot repeat a request, and a cancelled one is not carried out. Without
    requested_at the caller is a maintenance command, which needs paused work. The worker has no
    running job while it handles requests.
    """
    db.execute('BEGIN IMMEDIATE')
    if requested_at is None:
        require_quiet(db, staged=False)
        db.execute('DELETE FROM subtitle_requests WHERE file_id=? AND action=? AND result IS NULL', (file_id, action))
        return
    ended = db.execute('''
        DELETE FROM subtitle_requests WHERE file_id=? AND action=? AND requested_at=? AND result IS NULL
    ''', (file_id, action, requested_at))
    if not ended.rowcount:
        raise RequestWithdrawn


def unlink_caption(db, media, fd, target):
    """Delete a caption and its record in the caller's transaction."""
    output = target.output
    name = Path(output.caption_path).name
    removed = db.execute('DELETE FROM subtitle_outputs WHERE caption_path=? AND staging_name=? AND published=1',
                         (output.caption_path, output.staging_name))
    media.check_directory(target.video.parent, fd)
    exists = present(fd, output)
    if not removed.rowcount or (exists and not subtitle_files.owned(fd, name, output)):
        raise subtitle_files.MediaUnavailable('Generated caption changed')
    if exists:
        os.unlink(name, dir_fd=fd)
        os.fsync(fd)


def remove_caption(db, media, fd, file_id, target, action, requested_at, *, skip_reason=None):
    """Remove a saved caption, then queue its job again or record why it stays without one."""
    with db:
        begin(db, file_id, action, requested_at)
        if skip_reason is None:
            reset = db.execute('''
                UPDATE subtitle_jobs SET status='pending', attempts=0, retry_at=0, lease_until=0, claim_token=NULL,
                    claim_owner=NULL, inference_pending=0, skip_reason=NULL, last_error=NULL, language=NULL
                WHERE file_id=? AND path=? AND listed=1
            ''', (file_id, str(target.video)))
        else:
            reset = db.execute('''
                UPDATE subtitle_jobs SET status='skipped', skip_reason=?, last_error=NULL
                WHERE file_id=? AND path=? AND listed=1 AND status='finished'
            ''', (skip_reason, file_id, str(target.video)))
        if not reset.rowcount:
            raise subtitle_files.MediaUnavailable('The video changed')
        # Stash drops a missing caption when it scans the folder. A new one may never be made.
        queue(db, 'caption_scan', str(target.video.parent), commit=False)
        unlink_caption(db, media, fd, target)


def regenerate(db, media, policy, file_id, *, apply=False, requested_at=None):
    job = listed_job(db, file_id)
    if job is None:
        return 'not_listed'
    path, status, backfill = job
    if status != 'finished':
        return 'not_finished'
    if backfill and db.execute("SELECT value FROM settings WHERE key='subtitle_backfill'").fetchone() != ('1',):
        return 'backfill_disabled'
    video = Path(path)
    try:
        with media.directory(video.parent) as fd:
            result, target = regenerate_target(db, fd, policy, file_id, video, requested=requested_at is not None)
            if target is None or not apply:
                return result
            save_current(db, fd, file_id, target)
            remove_caption(db, media, fd, file_id, target, 'regenerate', requested_at)
    except OSError:
        if requested_at is not None:
            raise  # The worker decides whether to wait or to give up.
        return 'media_unavailable'
    return 'queued'


def remove(db, media, file_id, *, little_speech=None, apply=False, requested_at=None):
    """Remove a generated caption. little_speech(video, signature) can limit this to videos without speech."""
    job = listed_job(db, file_id)
    if job is None:
        return 'not_listed'
    path, status, _ = job
    if status != 'finished':
        return 'not_finished'
    video = Path(path)
    try:
        with media.directory(video.parent) as fd:
            signature = subtitle_files.signature(fd, video.name)
            if signature is None:
                return 'media_unavailable'
            output = generated_output(db, video)
            if output is None:
                return 'no_generated_caption'
            if not removable(db, fd, file_id, output, requested=requested_at is not None):
                return 'caption_edited_or_missing'
            if little_speech is not None:
                # An embedded track was extracted rather than transcribed, so it was not invented.
                if db.execute('SELECT language FROM subtitle_jobs WHERE file_id=?', (file_id,)).fetchone() == (None,):
                    return 'not_transcribed'
                if not little_speech(video, signature):
                    return 'has_speech'
            if not apply:
                return ELIGIBLE
            target = Target(video, signature, output)
            save_current(db, fd, file_id, target)
            remove_caption(db, media, fd, file_id, target, 'remove', requested_at,
                           skip_reason='caption_removed' if little_speech is None else 'little_speech')
    except OSError:
        if requested_at is not None:
            raise  # The worker decides whether to wait or to give up.
        return 'media_unavailable'
    except (subgen_client.SubgenError, subprocess.SubprocessError, ValueError):
        return 'not_measured'
    return 'removed'


def restore(db, media, file_id, *, apply=False, requested_at=None):
    job = listed_job(db, file_id)
    if job is None:
        return 'not_listed'
    video = Path(job[0])
    try:
        with media.directory(video.parent) as fd:
            result, target = restore_target(db, fd, file_id, video)
            if target is None or not apply:
                return result
            if target.output is not None:
                save_current(db, fd, file_id, target)
                # Keep the wanted copy newest, so that repeating an interrupted restore selects it again.
                save(db, file_id, target.payload, target.signature)
            with db:
                begin(db, file_id, 'restore', requested_at)
                finished = db.execute('''
                    UPDATE subtitle_jobs SET status='finished', retry_at=0, skip_reason=NULL, last_error=NULL
                    WHERE file_id=? AND path=?
                ''', (file_id, str(video)))
                if not finished.rowcount:
                    raise subtitle_files.MediaUnavailable('The video changed')
                # Check everything before the current caption is removed.
                output = subtitle_files.prepare(
                    media, fd, video, target.signature, target.payload, language=restored_language(fd, video),
                    ignore=Path(target.output.caption_path).name if target.output else None)
                if output is None:
                    raise CaptionInTheWay
                if target.output is not None:
                    unlink_caption(db, media, fd, target)
                # The worker publishes staged captions even while paused. Publishing here as well could race with it.
                if not subtitle_files.insert_staged(db, output, target.payload):
                    raise CaptionInTheWay
    except CaptionInTheWay:
        return 'other_caption_present'
    except OSError:
        if requested_at is not None:
            raise  # The worker decides whether to wait or to give up.
        return 'media_unavailable'
    return 'staged'


def run(db, db_path, file_ids, action, *, apply=False, destination=None):
    """Yield each file's result, after a queue backup when a change will be made."""
    file_ids = tuple(dict.fromkeys(file_ids))
    if apply:
        require_quiet(db)
        subtitle_queue.initialize(db)  # The sidecar adds new tables only while subtitles are on.
        if any(action(db, file_id) == ELIGIBLE for file_id in file_ids):
            print(f'SQLite backup saved to {backup_state(db_path, destination)}', flush=True)
    for file_id in file_ids:
        yield file_id, action(db, file_id, apply=apply)
