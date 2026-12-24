"""Read-only views of the subtitle queue, shared by the maintenance command and the API."""

from datetime import datetime, timezone
from pathlib import Path
import time

import subtitle_files
import subtitle_requests
import subtitle_retry


STATES = ('pending', 'running', 'failed', 'skipped', 'finished', 'not_scheduled')
# The queue also lists older videos while backfill is off, but the worker never claims them.
STATE = '''CASE WHEN status='pending' AND backfill=1
    AND COALESCE((SELECT value FROM settings WHERE key='subtitle_backfill'), '0') != '1'
    THEN 'not_scheduled' ELSE status END'''
JOB_FIELDS = f'file_id, path, {STATE}, backfill, attempts, skip_reason, last_error, language, retry_at'


def timestamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def written_at(nanoseconds):
    return timestamp(int(nanoseconds) // 10**9) if nanoseconds else None


def initialized(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='subtitle_jobs'").fetchone() is not None


def current_schema(db):
    """Subtitles may never have been enabled, or not since an older release created the tables."""
    def columns(table):
        return {row[1] for row in db.execute(f'PRAGMA table_info({table})')}

    return ({'language', 'skip_reason'} <= columns('subtitle_jobs')
            and 'caption_language' in columns('subtitle_outputs') and bool(columns('subtitle_saved')))


def summary(db, now):
    row = db.execute("SELECT value FROM settings WHERE key='subtitle_pause'").fetchone()
    pause = row[0] if row else 'none'
    active, backfill = db.execute('''
        SELECT count(*), coalesce(sum(backfill), 0) FROM subtitle_jobs
        WHERE status='running' AND lease_until>?
    ''', (now,)).fetchone()
    staged, = db.execute('SELECT count(*) FROM subtitle_outputs WHERE published=0').fetchone()
    hold = db.execute("SELECT value FROM settings WHERE key='subtitle_subgen_hold_until'").fetchone()
    if pause == 'none':
        state = 'running'
    else:
        state = 'draining' if (active if pause == 'all' else backfill) else 'paused'
    return dict(pause=pause, state=state, active=active, active_backfill=backfill, staged=staged,
                hold_until=float(hold[0]) if hold and float(hold[0]) > now else None)


def overview(db, now):
    counts = dict.fromkeys(STATES, 0)
    if not current_schema(db):
        return dict(initialized=False, pause='none', state='running', active=0, active_backfill=0, staged=0,
                    hold_until=None, counts=counts, current=None)
    counts.update(db.execute(f'SELECT {STATE} AS state, count(*) FROM subtitle_jobs WHERE listed=1 GROUP BY state'))
    current = db.execute('''
        SELECT file_id, path FROM subtitle_jobs WHERE status='running' AND lease_until>? LIMIT 1
    ''', (now,)).fetchone()
    return dict(summary(db, now), initialized=True, counts=counts,
                current=dict(file_id=current[0], path=current[1]) if current else None)


def caption_dates(db, paths):
    """Map each video path to the time its newest caption was written."""
    return dict(db.execute(f'''
        SELECT video_path, max(CAST(mtime AS INTEGER)) FROM subtitle_outputs
        WHERE published=1 AND video_path IN ({', '.join('?' * len(paths))}) GROUP BY video_path
    ''', paths))


def job_record(row, dates):
    file_id, path, state, backfill, attempts, skip_reason, last_error, language, retry_at = row
    return dict(file_id=file_id, path=path, state=state, origin='backfill' if backfill else 'new_imports',
                attempts=attempts, skip_reason=skip_reason, last_error=last_error, language=language,
                retry_at=timestamp(retry_at) if state == 'pending' and retry_at else None,
                caption_written_at=written_at(dates.get(path)))


def jobs(db, state, *, limit, offset, manage=False):
    """List one page of jobs. With manage, say which can be retried, and how many there are on every page."""
    if not current_schema(db):
        return dict(total=0, retryable=0, jobs=[])
    retry = subtitle_retry.RETRYABLE if manage else '0'
    total, = db.execute(f'SELECT count(*) FROM subtitle_jobs WHERE listed=1 AND {STATE}=?', (state,)).fetchone()
    retryable, = db.execute(f'SELECT count(*) FROM subtitle_jobs WHERE {STATE}=? AND {retry}', (state,)).fetchone()
    rows = db.execute(f'''
        SELECT {retry}, {JOB_FIELDS} FROM subtitle_jobs WHERE listed=1 AND {STATE}=?
        ORDER BY imported_at DESC, file_id LIMIT ? OFFSET ?
    ''', (state, limit, offset)).fetchall()
    dates = caption_dates(db, [path for _, _, path, *_ in rows])
    return dict(total=total, retryable=retryable,
                jobs=[dict(job_record(row, dates), retry=bool(can_retry)) for can_retry, *row in rows])


def caption_state(media, video, output):
    try:
        with media.directory(video.parent) as fd:
            return 'present' if subtitle_files.owned(fd, Path(output.caption_path).name, output) else 'changed_or_missing'
    except FileNotFoundError:
        return 'changed_or_missing'
    except OSError:
        return 'unavailable'


def captions(db, media, path):
    rows = db.execute(f'''
        SELECT {subtitle_files.OUTPUT_FIELDS} FROM subtitle_outputs
        WHERE video_path=? AND published=1 ORDER BY caption_path
    ''', (path,)).fetchall()
    for output in (subtitle_files.Output(*row) for row in rows):
        # Captions recorded before languages were stored are English. An empty value means unlabelled.
        language = 'en' if output.caption_language is None else output.caption_language or None
        yield dict(language=language, written_at=written_at(output.mtime),
                   state=caption_state(media, Path(path), output))


def files(db, media, file_ids, *, manage=False, policy=None):
    """Describe each file. With manage, include its request and the actions that are possible now."""
    ready = current_schema(db)
    records = []
    for file_id in file_ids:
        row = db.execute(f'SELECT {JOB_FIELDS} FROM subtitle_jobs WHERE listed=1 AND file_id=?',
                         (file_id,)).fetchone() if ready else None
        if row is None:
            records.append(dict(file_id=file_id, state='not_monitored'))
            continue
        record = job_record(row, caption_dates(db, [row[1]]))
        if record['state'] == 'finished' and subtitle_requests.being_processed(db, file_id):
            record['state'] = 'running'  # A restored caption is about to be published.
        saved = db.execute('SELECT 1 FROM subtitle_saved WHERE file_id=? LIMIT 1', (file_id,)).fetchone()
        request = subtitle_requests.current(db, media, policy, file_id, time.time()) if manage else None
        waiting = request is not None and request['reason'] is None
        actions = subtitle_requests.available(db, media, policy, file_id) if manage and not waiting else []
        records.append(dict(record, captions=list(captions(db, media, row[1])),
                            saved_copy=saved is not None, actions=actions, request=request))
    return records
