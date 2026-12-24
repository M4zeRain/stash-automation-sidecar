"""Preview and selectively requeue subtitle jobs under an operator pause."""

from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import subprocess
from uuid import uuid4

import subgen_client
import subtitle_files
from subtitle_tracks import embedded_tracks


PROTECTED_SKIPS = ('no_audio', 'no_speech', 'no_usable_subtitle_cues')
LEGACY_PROTECTED_SKIPS = ('video has no audio stream', 'Subgen returned no subtitle cues',
                          'Subgen returned no subtitle cues on the video timeline')


def file_filter(file_ids, parameters):
    if not file_ids:
        return ''
    parameters.extend(file_ids)
    return ' AND file_id IN (' + ','.join('?' for _ in file_ids) + ')'


def candidates(db, *, status=None, reason=None, file_ids=(), backfill_only=False):
    query = '''
        SELECT file_id, status FROM subtitle_jobs
        WHERE listed=1 AND status IN ('failed', 'skipped')
            AND (status != 'skipped' OR (
                COALESCE(skip_reason, '') NOT IN (?, ?, ?)
                AND COALESCE(last_error, '') NOT IN (?, ?, ?)
            ))
    '''
    parameters = [*PROTECTED_SKIPS, *LEGACY_PROTECTED_SKIPS]
    if status:
        query += ' AND status=?'
        parameters.append(status)
    if reason:
        query += ' AND (skip_reason=? OR last_error=?)'
        parameters.extend((reason, reason))
    if backfill_only:
        query += ' AND backfill=1'
    query += file_filter(file_ids, parameters)
    return db.execute(query + ' ORDER BY file_id', parameters).fetchall()


def backup_state(db_path, destination):
    if destination is None:
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        destination = db_path.with_name(f'{db_path.stem}.subtitle-backup-{stamp}-{uuid4().hex[:8]}.db')
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        # A separate read connection can take the snapshot while apply holds a write reservation.
        with (closing(sqlite3.connect(f'{db_path.resolve().as_uri()}?mode=ro', uri=True, timeout=5)) as source,
              closing(sqlite3.connect(destination, timeout=5)) as target):
            source.backup(target)
    except (OSError, sqlite3.Error):
        destination.unlink(missing_ok=True)
        raise
    return destination


def require_quiet(db, *, staged=True):
    if db.execute("SELECT value FROM settings WHERE key='subtitle_pause'").fetchone() != ('all',):
        raise ValueError('Pause all subtitle work before applying this change')
    if db.execute("SELECT 1 FROM subtitle_jobs WHERE status='running' LIMIT 1").fetchone():
        raise ValueError('Wait for the running subtitle claims to settle or recover')
    if staged and db.execute('SELECT 1 FROM subtitle_outputs WHERE published=0 LIMIT 1').fetchone():
        raise ValueError('Wait for staged subtitle outputs to recover')


def apply_requeue(db, db_path, *, destination=None, **selection):
    if not (selection.get('reason') or selection.get('file_ids') or selection.get('status') == 'failed'):
        raise ValueError('Applying a requeue for skipped jobs requires a reason or file ID')
    with db:
        db.execute('BEGIN IMMEDIATE')
        rows = candidates(db, **selection)
        if not rows:
            return rows, None
        require_quiet(db)
        backup = backup_state(db_path, destination)
        db.executemany('''
            UPDATE subtitle_jobs SET status='pending', attempts=0, retry_at=0, lease_until=0,
                claim_token=NULL, claim_owner=NULL, inference_pending=0, skip_reason=NULL, last_error=NULL
            WHERE file_id=?
        ''', ((file_id,) for file_id, _ in rows))
    return rows, backup


def audit_embedded(db, media, policy, *, file_ids=()):
    """Inspect eligible historical skips without writing state or contacting a service."""
    if not media.available():
        raise ValueError('The media sentinel or watched roots are unavailable')
    parameters = []
    query = '''
        SELECT file_id, path FROM subtitle_jobs
        WHERE listed=1 AND status='skipped' AND (
            skip_reason='existing_embedded_caption' OR (skip_reason IS NULL AND last_error IS NULL)
        )
    ''' + file_filter(file_ids, parameters)
    for file_id, path in db.execute(query + ' ORDER BY file_id', parameters).fetchall():
        video = Path(path)
        try:
            yield file_id, audit_file(media, policy, video)
        except OSError:
            yield file_id, 'media_unavailable'
        except (ValueError, subprocess.SubprocessError):
            yield file_id, 'probe_failed'


def audit_file(media, policy, video):
    with media.directory(video.parent) as fd:
        initial = subtitle_files.signature(fd, video.name)
        if initial is None:
            return 'media_unavailable'
        if subtitle_files.ambiguous_video_stem(fd, video):
            return 'ambiguous_video_basename'
        present = subtitle_files.present_languages(fd, video)
        if not policy.extract_non_preferred and not policy.missing(present):
            return 'preferred_caption_present'
        with subtitle_files.source_file(fd, video.name, initial) as source:
            metadata = subgen_client.probe_media(source)
        media.check_directory(video.parent, fd)
        if subtitle_files.signature(fd, video.name) != initial:
            return 'media_unavailable'
        tracks, ambiguous = embedded_tracks(metadata, policy, present)
        eligible = sorted(code or 'unknown' for code in tracks if not subtitle_files.caption_blocked(
            fd, video, subtitle_files.caption_path(video, code), code,
        ))
        if eligible:
            return 'extractable ' + ','.join(eligible)
        if ambiguous:
            return 'ambiguous_embedded_caption'
        if any(stream.get('codec_type') == 'subtitle' for stream in metadata.get('streams', [])):
            return 'no_eligible_embedded_caption'
        return 'no_embedded_caption'
