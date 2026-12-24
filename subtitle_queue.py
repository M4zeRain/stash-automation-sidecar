"""Persistent subtitle candidates and claims in the sidecar's state database."""

from contextlib import contextmanager
from datetime import datetime
import fcntl
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4


class Claim(NamedTuple):
    file_id: str
    path: str
    token: str
    attempts: int


@contextmanager
def worker_slot(db_path):
    """Hold the queue's OS lock until the worker exits."""
    db_path = Path(db_path).resolve()
    lock_path = db_path.with_name(db_path.name + '.subtitle.lock')
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield uuid4().hex


def initialize(db):
    db.execute('''
        CREATE TABLE IF NOT EXISTS subtitle_jobs (
            file_id TEXT PRIMARY KEY,
            path TEXT NOT NULL,
            imported_at REAL NOT NULL,
            modified_at TEXT NOT NULL,
            size INTEGER NOT NULL,
            backfill INTEGER NOT NULL,
            listed INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            retry_at REAL NOT NULL DEFAULT 0,
            lease_until REAL NOT NULL DEFAULT 0,
            claim_token TEXT,
            last_error TEXT
        )
    ''')
    columns = {row[1] for row in db.execute('PRAGMA table_info(subtitle_jobs)')}
    for name, kind in (
        ('language', 'TEXT'), ('signature', 'TEXT'), ('stable_since', 'REAL'), ('skip_reason', 'TEXT'),
        ('claim_owner', 'TEXT'), ('inference_pending', 'INTEGER NOT NULL DEFAULT 0'),
    ):
        if name not in columns:
            db.execute(f'ALTER TABLE subtitle_jobs ADD COLUMN {name} {kind}')
    db.execute('''
        CREATE TABLE IF NOT EXISTS subtitle_outputs (
            caption_path TEXT PRIMARY KEY,
            video_path TEXT NOT NULL,
            signature TEXT NOT NULL,
            staging_name TEXT NOT NULL,
            device TEXT NOT NULL,
            inode TEXT NOT NULL,
            mtime TEXT NOT NULL,
            digest TEXT NOT NULL,
            payload BLOB,
            published INTEGER NOT NULL DEFAULT 0,
            scan_pending INTEGER NOT NULL DEFAULT 0,
            checked_at REAL NOT NULL DEFAULT 0,
            missing_since REAL,
            caption_language TEXT
        )
    ''')
    if 'caption_language' not in {row[1] for row in db.execute('PRAGMA table_info(subtitle_outputs)')}:
        db.execute('ALTER TABLE subtitle_outputs ADD COLUMN caption_language TEXT')
    db.execute('''
        CREATE TABLE IF NOT EXISTS subtitle_saved (
            file_id TEXT NOT NULL,
            digest TEXT NOT NULL,
            payload BLOB NOT NULL,
            video_identity TEXT NOT NULL,
            PRIMARY KEY (file_id, digest)
        )
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS subtitle_requests (
            file_id TEXT PRIMARY KEY,
            action TEXT NOT NULL,
            requested_at REAL NOT NULL,
            caption TEXT,
            finished_at REAL,
            result TEXT
        )
    ''')


def discover(db, scenes, roots, *, now, backfill, several_languages=False):
    """Record all monitored Stash video files from a complete scene listing."""
    files = {}
    for scene in scenes:
        for video in scene.get('files') or []:
            path = Path(video['path'])
            if not path.is_absolute() or '..' in path.parts or path.name.startswith('.'):
                continue
            if not any(root in path.parents for root in roots):
                continue
            imported = datetime.fromisoformat(video['created_at'])
            if imported.utcoffset() is None:
                raise ValueError('Stash video creation time has no timezone')
            files[str(video['id'])] = (str(path), imported.timestamp(), video['mod_time'], video['size'])

    with db:
        db.execute("""
            INSERT INTO settings(key, value) VALUES ('subtitle_baseline', ?)
            ON CONFLICT(key) DO NOTHING
        """, (str(now),))
        cutoff = float(db.execute("SELECT value FROM settings WHERE key='subtitle_baseline'").fetchone()[0])
        db.execute("""
            INSERT INTO settings(key, value) VALUES ('subtitle_backfill', ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE value != excluded.value
        """, ('1' if backfill else '0',))
        previously_listed = {row[0] for row in db.execute('SELECT file_id FROM subtitle_jobs WHERE listed=1')}
        db.executemany('UPDATE subtitle_jobs SET listed=0 WHERE file_id=?',
                       ((file_id,) for file_id in previously_listed - files.keys()))
        db.executemany('''
            INSERT INTO subtitle_jobs(file_id, path, imported_at, modified_at, size, backfill)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(file_id) DO UPDATE SET listed=1 WHERE listed=0
        ''', ((file_id, *video, video[1] <= cutoff) for file_id, video in files.items()))
        # A renamed video must not get back a caption that was removed by choice. One whose captions
        # were all followed is still finished, also if backfill has been turned off since. With several
        # languages, one that came from elsewhere may be missing now, so the worker checks again if it can.
        db.executemany('''
            UPDATE subtitle_jobs SET path=?, imported_at=?, backfill=?
            WHERE file_id=? AND (modified_at, size) = (?, ?) AND path != ? AND (
                (status='skipped' AND skip_reason='caption_removed') OR (status='finished' AND NOT ?
                    AND EXISTS (SELECT 1 FROM subtitle_outputs WHERE video_path=? AND published=1)
                    AND NOT EXISTS (SELECT 1 FROM subtitle_outputs WHERE video_path=subtitle_jobs.path)))
        ''', ((path, imported, imported <= cutoff, file_id, modified, size, path,
               several_languages and (backfill or imported > cutoff), path)
              for file_id, (path, imported, modified, size) in files.items()))
        db.executemany('''
            UPDATE subtitle_jobs SET path=?, imported_at=?, modified_at=?, size=?, backfill=?,
                status='pending', attempts=0, retry_at=0, lease_until=0, claim_token=NULL, last_error=NULL,
                language=NULL, signature=NULL, stable_since=NULL, skip_reason=NULL,
                claim_owner=NULL, inference_pending=0
            WHERE file_id=? AND (status != 'running' OR (claim_owner IS NULL AND lease_until <= ?))
                AND (path, imported_at, modified_at, size) != (?, ?, ?, ?)
        ''', ((*video, video[1] <= cutoff, file_id, now, *video) for file_id, video in files.items()))


def claim(db, *, now, lease_seconds, backfill_interval=0, owner=None):
    """Claim the newest eligible job if no worker already holds a live claim."""
    with db:
        rows = db.execute('''
            UPDATE subtitle_jobs SET status='running', attempts=attempts+1, lease_until=?, claim_token=?,
                claim_owner=?, inference_pending=0
            WHERE file_id = (
                SELECT file_id FROM subtitle_jobs
                WHERE listed=1 AND retry_at <= ?
                    AND (status='pending' OR (status='running' AND lease_until <= ?
                        AND (claim_owner IS NULL OR claim_owner=?)))
                    AND COALESCE((SELECT value FROM settings WHERE key='subtitle_pause'), 'none') != 'all'
                    AND (backfill=0 OR ((SELECT value FROM settings WHERE key='subtitle_backfill')='1'
                        AND COALESCE((SELECT value FROM settings WHERE key='subtitle_pause'), 'none') != 'backfill'
                        AND COALESCE((SELECT CAST(value AS REAL) FROM settings WHERE key='subtitle_backfill_at'), 0) <= ?))
                    AND NOT EXISTS (SELECT 1 FROM subtitle_outputs WHERE published=0 AND video_path=subtitle_jobs.path)
                ORDER BY imported_at DESC, file_id LIMIT 1
            ) AND NOT EXISTS (
                SELECT 1 FROM subtitle_jobs WHERE status='running' AND lease_until > ?
            )
            RETURNING file_id, path, claim_token, attempts
        ''', (now + lease_seconds, uuid4().hex, owner, now, now, owner, now - backfill_interval, now)).fetchall()
    return Claim(*rows[0]) if rows else None


def renew(db, job, *, now, lease_seconds):
    """Keep the original claim live for the next bounded subprocess or request."""
    with db:
        result = db.execute('''
            UPDATE subtitle_jobs SET lease_until=max(lease_until, ?)
            WHERE file_id=? AND status='running' AND claim_token=? AND lease_until>?
        ''', (now + lease_seconds, job.file_id, job.token, now))
    return result.rowcount == 1


def settle(db, job, *, now, status, retry_at=0, error=None, count_attempt=True, skip_reason=None):
    """Record a result or defer a retry while the original claim is still valid."""
    if status not in ('pending', 'skipped', 'finished', 'failed'):
        raise ValueError(f'Invalid subtitle job status: {status}')
    if (status == 'skipped') != bool(skip_reason):
        raise ValueError('A skip reason is required only for skipped subtitle jobs')
    with db:
        result = db.execute('''
            UPDATE subtitle_jobs SET status=?, retry_at=?, last_error=?, skip_reason=?, lease_until=0, claim_token=NULL,
                attempts=attempts-?, claim_owner=NULL, inference_pending=0
            WHERE file_id=? AND status='running' AND claim_token=? AND lease_until > ?
        ''', (status, retry_at, error, skip_reason, int(not count_attempt), job.file_id, job.token, now))
    return result.rowcount == 1


def observe(db, job, signature, *, now, stable_seconds):
    with db:
        result = db.execute('''
            UPDATE subtitle_jobs SET stable_since=CASE WHEN signature=? THEN stable_since ELSE ? END,
                language=CASE WHEN signature=? THEN language END, signature=?
            WHERE file_id=? AND claim_token=? AND listed=1 AND lease_until>?
            RETURNING stable_since, language
        ''', (signature, now, signature, signature, job.file_id, job.token, now)).fetchall()
    if not result:
        return False, None
    observed_at, language = result[0]
    return now - observed_at >= stable_seconds, language


def inference_started(db, job, now):
    with db:
        result = db.execute('''
            UPDATE subtitle_jobs SET inference_pending=1
            WHERE file_id=? AND status='running' AND claim_token=? AND lease_until > ?
        ''', (job.file_id, job.token, now))
        if not result.rowcount:
            return False
        db.execute('''
            INSERT INTO settings(key, value)
            SELECT 'subtitle_backfill_at', ? FROM subtitle_jobs WHERE file_id=? AND claim_token=? AND backfill=1
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
        ''', (str(now), job.file_id, job.token))
    return True


def inference_finished(db, job):
    with db:
        db.execute('UPDATE subtitle_jobs SET inference_pending=0 WHERE file_id=? AND claim_token=?',
                   (job.file_id, job.token))


def hold_inference(db, until):
    db.execute('''
        INSERT INTO settings(key, value) VALUES ('subtitle_subgen_hold_until', ?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        WHERE CAST(settings.value AS REAL) < CAST(excluded.value AS REAL)
    ''', (str(until),))


def recover_abandoned(db, owner):
    """Recover previous lock owners after attempting to replay their staged captions."""
    abandoned = db.execute('''
        SELECT file_id, inference_pending, lease_until FROM subtitle_jobs
        WHERE status='running' AND claim_owner IS NOT NULL AND claim_owner != ?
            AND NOT EXISTS (SELECT 1 FROM subtitle_outputs WHERE published=0 AND video_path=subtitle_jobs.path)
    ''', (owner,)).fetchall()
    if not abandoned:
        return 0
    with db:
        hold_until = max((until for _, pending, until in abandoned if pending), default=0)
        if hold_until:
            # The previous worker is gone, but a request it submitted may still run.
            hold_inference(db, hold_until)
        db.executemany('''
            UPDATE subtitle_jobs SET status='pending', attempts=max(attempts-1, 0), retry_at=0,
                lease_until=0, claim_token=NULL, claim_owner=NULL, inference_pending=0
            WHERE file_id=?
        ''', ((file_id,) for file_id, _, _ in abandoned))
    return len(abandoned)


def set_pause(db, scope):
    if scope not in ('none', 'backfill', 'all'):
        raise ValueError(f'Invalid subtitle pause scope: {scope}')
    with db:
        db.execute('''
            INSERT INTO settings(key, value) VALUES ('subtitle_pause', ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
        ''', (scope,))


def record_language(db, job, language):
    with db:
        db.execute('UPDATE subtitle_jobs SET language=? WHERE file_id=? AND claim_token=?',
                   (language, job.file_id, job.token))
