"""Put failed or skipped videos back in the subtitle queue, without a pause.

Each update checks the job's state itself, so it never touches a job that the worker has claimed.
"""

# The other reasons would give the same result again, or belong to a caption that was removed by choice.
SKIP_REASONS = ('existing_external_caption', 'existing_embedded_caption', 'caption_already_exists',
                'ambiguous_embedded_caption', 'ambiguous_video_basename', 'preferred_language_unavailable')
BACKFILL_ON = "COALESCE((SELECT value FROM settings WHERE key='subtitle_backfill'), '0')='1'"
REQUEST_WAITING = '''EXISTS (SELECT 1 FROM subtitle_requests
    WHERE subtitle_requests.file_id=subtitle_jobs.file_id AND subtitle_requests.result IS NULL)'''
RETRYABLE = f'''(listed=1 AND (backfill=0 OR {BACKFILL_ON}) AND NOT {REQUEST_WAITING}
    AND (status='failed' OR (status='skipped' AND COALESCE(skip_reason, '') IN ({', '.join(map(repr, SKIP_REASONS))}))))'''


def requeue(db, condition, parameters=()):
    with db:
        return db.execute(f'''
            UPDATE subtitle_jobs SET status='pending', attempts=0, retry_at=0, lease_until=0, claim_token=NULL,
                claim_owner=NULL, inference_pending=0, skip_reason=NULL, last_error=NULL
            WHERE {RETRYABLE} AND {condition}
        ''', parameters).rowcount


def retry_failed(db):
    """Retry every failed video and return their number."""
    return requeue(db, "status='failed'")


def retry(db, file_id):
    """Retry one video, or return the reason why it is not possible."""
    if requeue(db, 'file_id=?', (file_id,)):
        return None
    row = db.execute(f'''
        SELECT status IN ('failed', 'skipped'), backfill=0 OR {BACKFILL_ON}, {REQUEST_WAITING}
        FROM subtitle_jobs WHERE file_id=? AND listed=1
    ''', (file_id,)).fetchone()
    if row is None:
        return 'not_listed'
    unsuccessful, scheduled, waiting = row
    if unsuccessful and not scheduled:
        return 'backfill_disabled'
    if unsuccessful and waiting:
        return 'request_waiting'
    return 'nothing_to_retry'
