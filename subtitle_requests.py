"""Caption changes requested in the Stash plugin.

The API stores a request. The subtitle worker carries it out between videos, so that only
one thread changes captions and no work has to be paused.
"""

import logging
from pathlib import Path

import subtitle_regenerate
from subtitle_regenerate import ELIGIBLE


ACTIONS = ('remove', 'regenerate', 'restore')
DONE = ('removed', 'queued', 'staged')
KEEP_SECONDS = 24 * 3600
log = logging.getLogger('stash-automation.subtitles')


def attempt(db, media, policy, file_id, action, **options):
    if action == 'regenerate':
        return subtitle_regenerate.regenerate(db, media, policy, file_id, **options)
    if action == 'restore':
        return subtitle_regenerate.restore(db, media, file_id, **options)
    return subtitle_regenerate.remove(db, media, file_id, **options)


def being_processed(db, file_id):
    """The video has a running job, or a caption that has not been published yet."""
    return db.execute('''
        SELECT 1 FROM subtitle_jobs WHERE file_id=? AND (status='running'
            OR EXISTS (SELECT 1 FROM subtitle_outputs WHERE video_path=path AND published=0))
    ''', (file_id,)).fetchone() is not None


def rediscovered(db, file_id):
    """A renamed video is queued again until the worker finds its caption. Until then nothing can be removed."""
    return db.execute('''
        SELECT 1 FROM subtitle_jobs JOIN subtitle_outputs ON video_path=path AND published=1
        WHERE file_id=? AND listed=1 AND status='pending' AND (backfill=0
            OR EXISTS (SELECT 1 FROM settings WHERE key='subtitle_backfill' AND value='1')) LIMIT 1
    ''', (file_id,)).fetchone() is not None


def moving(db, file_id, moves):
    """Until a rename settles, the caption is still recorded under the video's old path.

    The job can have either path, because Stash knows the new one at once if it did the renaming.
    """
    row = db.execute('SELECT path FROM subtitle_jobs WHERE file_id=?', (file_id,)).fetchone()
    return moves is not None and row is not None and moves.involves(row[0])


def paused(db, file_id):
    return db.execute('''
        SELECT 1 FROM settings WHERE key='subtitle_pause' AND (value='all'
            OR (value='backfill' AND EXISTS (SELECT 1 FROM subtitle_jobs WHERE file_id=? AND backfill=1)))
    ''', (file_id,)).fetchone() is not None


def held(db, file_id, action):
    """Regenerating removes the old caption first, so keep it until the video can be processed."""
    return action == 'regenerate' and paused(db, file_id)


def caption(db, file_id):
    """The current generated caption. Its staging name is unique and survives a rename."""
    job = subtitle_regenerate.listed_job(db, file_id)
    output = subtitle_regenerate.generated_output(db, Path(job[0])) if job else None
    return output.staging_name if output else None


def add(db, media, policy, file_id, action, *, now):
    """Store a request, or return the reason why it is not possible."""
    if action == 'cancel':
        with db:
            cancelled = db.execute('DELETE FROM subtitle_requests WHERE file_id=? AND result IS NULL', (file_id,))
        return None if cancelled.rowcount else 'nothing_to_cancel'
    if being_processed(db, file_id):
        return 'being_processed'
    made_for = caption(db, file_id)
    result = attempt(db, media, policy, file_id, action)
    if result != ELIGIBLE:
        return result
    with db:
        db.execute('INSERT OR REPLACE INTO subtitle_requests(file_id, action, requested_at, caption) VALUES (?, ?, ?, ?)',
                   (file_id, action, now, made_for))
    return None


def current(db, media, policy, file_id, now):
    """Describe a waiting request, or one that failed in the last day."""
    row = db.execute('SELECT action, finished_at, result FROM subtitle_requests WHERE file_id=?', (file_id,)).fetchone()
    if row is None:
        return None
    action, finished_at, result = row
    if result is not None:
        return dict(action=action, reason=result, waits_for=None) if finished_at > now - KEEP_SECONDS else None
    settling = action != 'restore' and rediscovered(db, file_id)
    if held(db, file_id, action) or (settling and paused(db, file_id)):
        waits_for = 'pause'
    elif db.execute("SELECT 1 FROM subtitle_jobs WHERE status='running' AND lease_until>? LIMIT 1", (now,)).fetchone():
        waits_for = 'video'
    elif attempt(db, media, policy, file_id, action) == 'media_unavailable':
        waits_for = 'media'
    else:
        waits_for = 'worker'
    return dict(action=action, reason=None, waits_for=waits_for)


def available(db, media, policy, file_id):
    if being_processed(db, file_id):
        return []
    return [action for action in ACTIONS if attempt(db, media, policy, file_id, action) == ELIGIBLE]


def finish(db, file_id, action, requested_at, *, now, result):
    with db:
        db.execute('''
            UPDATE subtitle_requests SET finished_at=?, result=? WHERE file_id=? AND action=? AND requested_at=?
        ''', (now, result, file_id, action, requested_at))


def run(db, media, policy, *, now, moves=None):
    """Carry out the waiting requests. A change ends its own request in the same transaction."""
    changed = False
    rows = db.execute('''
        SELECT file_id, action, requested_at, caption, finished_at FROM subtitle_requests ORDER BY requested_at
    ''')
    for file_id, action, requested_at, made_for, finished_at in rows.fetchall():
        if finished_at is not None:
            if finished_at <= now - KEEP_SECONDS:
                with db:
                    db.execute('DELETE FROM subtitle_requests WHERE file_id=? AND finished_at=?', (file_id, finished_at))
            continue
        if (held(db, file_id, action) or being_processed(db, file_id)
                or (action != 'restore' and rediscovered(db, file_id)) or moving(db, file_id, moves)):
            continue
        if caption(db, file_id) not in (None, made_for):
            # For example, an older release replaced it after a rollback.
            log.warning('Subtitle request dropped: %s for file %s: the subtitle is newer', action, file_id)
            finish(db, file_id, action, requested_at, now=now, result='subtitle_changed')
            continue
        try:
            result = attempt(db, media, policy, file_id, action, apply=True, requested_at=requested_at)
        except subtitle_regenerate.RequestWithdrawn:
            continue
        except OSError as exc:
            # Wait for missing media. Any other file error would only repeat.
            result = attempt(db, media, policy, file_id, action)
            if result == ELIGIBLE:
                log.warning('Subtitle request failed: %s for file %s: %s', action, file_id, exc)
                result = 'failed'
        except Exception:
            log.exception('Subtitle request failed: %s for file %s', action, file_id)
            result = 'failed'
        if result in DONE:
            log.info('Subtitle request done: %s for file %s', action, file_id)
            changed = True
        elif result != 'media_unavailable':  # A renamed video is found again after Stash has scanned it.
            log.warning('Subtitle request refused: %s for file %s: %s', action, file_id, result)
            finish(db, file_id, action, requested_at, now=now, result=result)
    return changed
