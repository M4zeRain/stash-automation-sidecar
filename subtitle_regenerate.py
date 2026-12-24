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
from subtitle_requeue import backup_state, require_quiet


ELIGIBLE = 'eligible'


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


def regenerate_target(db, fd, policy, video):
    signature = subtitle_files.signature(fd, video.name)
    if signature is None:
        return 'media_unavailable', None
    output = generated_output(db, video)
    if output is None:
        return 'no_generated_caption', None
    caption = Path(output.caption_path)
    if not subtitle_files.owned(fd, caption.name, output):
        return 'caption_edited_or_missing', None
    # Any caption that satisfies the worker would stop it from generating a new one.
    if policy is None:
        satisfied = subtitle_files.existing_caption(fd, video, ignore=caption.name)
    else:
        satisfied = not policy.missing(subtitle_files.present_languages(fd, video, ignore=caption.name))
    if satisfied or subtitle_files.caption_blocked(fd, video, caption, 'en', ignore=caption.name):
        return 'other_caption_present', None
    return ELIGIBLE, Target(video, signature, output)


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
    if subtitle_files.caption_blocked(fd, video, caption, 'en', ignore=caption.name if output else None):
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


def end_request(db, file_id, action):
    """Drop the plugin's request in the transaction that carries it out, so that a restart cannot repeat it."""
    db.execute('DELETE FROM subtitle_requests WHERE file_id=? AND action=? AND result IS NULL', (file_id, action))


def remove_caption(db, media, fd, file_id, target, action, *, skip_reason=None, in_worker=False):
    """Remove a saved caption, then queue its job again or record why it stays without one.

    Other callers need paused work. The worker has no running job while it does this.
    """
    output = target.output
    name = Path(output.caption_path).name
    with db:
        db.execute('BEGIN IMMEDIATE')
        if not in_worker:
            require_quiet(db, staged=False)
        if action != 'restore':
            end_request(db, file_id, action)  # Restoring still has to stage the other caption.
        removed = db.execute('DELETE FROM subtitle_outputs WHERE caption_path=? AND staging_name=? AND published=1',
                             (output.caption_path, output.staging_name))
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
            # Stash drops a missing caption when it scans the folder.
            queue(db, 'caption_scan', str(target.video.parent), commit=False)
        media.check_directory(target.video.parent, fd)
        if not (removed.rowcount and reset.rowcount and subtitle_files.owned(fd, name, output)):
            raise subtitle_files.MediaUnavailable('Generated caption or its video changed')
        os.unlink(name, dir_fd=fd)
        os.fsync(fd)


def regenerate(db, media, policy, file_id, *, apply=False, in_worker=False):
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
            result, target = regenerate_target(db, fd, policy, video)
            if target is None or not apply:
                return result
            save(db, file_id, read_caption(fd, target.output), target.signature)
            remove_caption(db, media, fd, file_id, target, 'regenerate', in_worker=in_worker)
    except OSError:
        return 'media_unavailable'
    return 'queued'


def remove(db, media, file_id, *, little_speech=None, apply=False, in_worker=False):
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
            if not subtitle_files.owned(fd, Path(output.caption_path).name, output):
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
            save(db, file_id, read_caption(fd, output), signature)
            remove_caption(db, media, fd, file_id, target, 'remove', in_worker=in_worker,
                           skip_reason='caption_removed' if little_speech is None else 'little_speech')
    except OSError:
        return 'media_unavailable'
    except (subgen_client.SubgenError, subprocess.SubprocessError, ValueError):
        return 'not_measured'
    return 'removed'


def restore(db, media, file_id, *, apply=False, in_worker=False):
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
                save(db, file_id, read_caption(fd, target.output), target.signature)
                # Keep the wanted copy newest, so that repeating an interrupted restore selects it again.
                save(db, file_id, target.payload, target.signature)
                remove_caption(db, media, fd, file_id, target, 'restore', in_worker=in_worker)
            if not in_worker:
                require_quiet(db, staged=False)
            # The worker publishes staged captions even while paused. Publishing here as well could race with it.
            if subtitle_files.stage(db, media, fd, video, target.signature, target.payload, language='en') is None:
                return 'other_caption_present'
    except OSError:
        return 'media_unavailable'
    with db:
        end_request(db, file_id, 'restore')
        db.execute('''
            UPDATE subtitle_jobs SET status='finished', retry_at=0, skip_reason=NULL, last_error=NULL
            WHERE file_id=? AND path=?
        ''', (file_id, str(video)))
    return 'staged'


def run(db, db_path, file_ids, action, *, apply=False, destination=None):
    """Yield each file's result, after a queue backup when a change will be made."""
    file_ids = tuple(dict.fromkeys(file_ids))
    if apply:
        require_quiet(db)
        if any(action(db, file_id) == ELIGIBLE for file_id in file_ids):
            print(f'SQLite backup saved to {backup_state(db_path, destination)}', flush=True)
    for file_id in file_ids:
        yield file_id, action(db, file_id, apply=apply)
