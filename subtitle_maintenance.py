"""Pause, inspect, and selectively requeue or regenerate subtitles."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from functools import cache
import json
from pathlib import Path
import sqlite3
import time

import subtitle_queue
import subtitle_requeue


def report(db, now):
    with db:
        db.execute('BEGIN')
        row = db.execute("SELECT value FROM settings WHERE key='subtitle_pause'").fetchone()
        scope = row[0] if row else 'none'
        running, backfill = db.execute('''
            SELECT count(*), coalesce(sum(backfill), 0) FROM subtitle_jobs
            WHERE status='running' AND lease_until>?
        ''', (now,)).fetchone()
        staged, = db.execute('SELECT count(*) FROM subtitle_outputs WHERE published=0').fetchone()
        hold = db.execute("SELECT value FROM settings WHERE key='subtitle_subgen_hold_until'").fetchone()
    if scope == 'none':
        state = 'running'
    else:
        state = 'draining' if (running if scope == 'all' else backfill) else 'paused'
    print(f'pause={scope} state={state} active={running} active_backfill={backfill} staged={staged}')
    if hold and float(hold[0]) > now:
        until = datetime.fromtimestamp(float(hold[0]), timezone.utc)
        print(f'Subgen inference held until {until.isoformat(timespec="seconds")}')


def report_queue(db, *, timing=False):
    with db:
        db.execute('BEGIN')
        initialized = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='subtitle_jobs'"
        ).fetchone()
        if not initialized:
            print('Subtitle queue has not been initialized.')
            return
        setting = db.execute("SELECT value FROM settings WHERE key='subtitle_backfill'").fetchone()
        counts = db.execute("""
            SELECT backfill, status, count(*) FROM subtitle_jobs
            WHERE listed=1 GROUP BY backfill, status ORDER BY backfill, status
        """).fetchall()
        if timing:
            submission = db.execute("SELECT value FROM settings WHERE key='subtitle_backfill_at'").fetchone()

    print(f'queue_backfill={setting[0] if setting else "waiting_for_reconciliation"}')
    if timing:
        report_backfill_timing(submission)
    if not counts:
        print('No listed subtitle jobs.')
    for backfill, status, count in counts:
        origin = 'backfill' if backfill else 'new_imports'
        print(f'{origin} {status} {count}')


def report_backfill_timing(submission):
    from subtitle_worker import configured_backfill_interval

    interval = configured_backfill_interval()
    print(f'backfill_interval_seconds={interval:g}')
    if not submission:
        print('last_backfill_inference=none backfill_cooldown_until=none')
        return
    last = float(submission[0])
    last_utc = datetime.fromtimestamp(last, timezone.utc).isoformat()
    end = last + interval
    cooldown_until = datetime.fromtimestamp(end, timezone.utc).isoformat() if end > time.time() else 'none'
    print(f'last_backfill_inference={last_utc} backfill_cooldown_until={cooldown_until}')


FILE_SCENES = """
query($path: String!) {
    findFiles(file_filter: {path: {value: $path, modifier: EQUALS}}) {
        files { id ... on VideoFile { scenes { id } } }
    }
}
"""


def lookup_scene_ids(file_id, path):
    from automation import gql

    files = gql(FILE_SCENES, {'path': path})['findFiles']['files']
    # A different file may have taken the original path before reconciliation.
    return sorted({scene['id'] for file in files if file['id'] == file_id for scene in file.get('scenes', [])})


def report_jobs(db, *, status, language, backfill_only, scene_ids=False):
    rows = db.execute("""
        SELECT file_id, path, status, backfill, attempts, skip_reason, last_error, language, retry_at
        FROM subtitle_jobs
        WHERE listed=1 AND (:status IS NULL OR status=:status)
            AND (:language IS NULL OR language=:language) AND (NOT :backfill_only OR backfill=1)
        ORDER BY imported_at DESC, file_id
    """, dict(status=status, language=language, backfill_only=backfill_only)).fetchall()
    for row in rows:
        file_id, path, job_status, backfill, attempts, skip_reason, last_error, detected_language, retry_at = row
        record = dict(
            file_id=file_id, status=job_status, origin='backfill' if backfill else 'new_imports',
            attempts=attempts, skip_reason=skip_reason, last_error=last_error, detected_language=detected_language,
        )
        if job_status == 'pending':
            record['retry_at'] = datetime.fromtimestamp(retry_at, timezone.utc).isoformat() if retry_at else None
        if scene_ids:
            record['scene_ids'] = lookup_scene_ids(file_id, path)
        print(json.dumps(record))


def check_languages(db, **selection):
    import requests

    from automation import MEDIA_SENTINEL, ROOTS
    import subgen_client
    from subtitle_files import Media
    import subtitle_language
    from subtitle_worker import Config

    config = Config.from_env()
    subtitle_language.require_idle(db)
    with requests.Session() as http:
        http.trust_env = False
        admission = subgen_client.Admission(http, config.meminfo, config.pressure, config.llama_props,
                                            config.sleeping_gib, config.loaded_gib, config.full_avg60)
        subgen = subgen_client.Subgen(http, config.url, config.asr_timeout)
        for record in subtitle_language.check_finished(
            db, Media(ROOTS, MEDIA_SENTINEL), admission, subgen, config.max_duration,
            config.noise_languages, **selection,
        ):
            print(json.dumps(record), flush=True)


def check_speech(db, **selection):
    from automation import MEDIA_SENTINEL, ROOTS
    from subtitle_files import Media
    import subtitle_speech
    from subtitle_worker import Config

    config = Config.from_env()
    for record in subtitle_speech.check_finished(db, Media(ROOTS, MEDIA_SENTINEL), config.max_duration,
                                                 config.min_speech_seconds, **selection):
        print(json.dumps(record), flush=True)


def replace_captions(db, db_path, args):
    from automation import MEDIA_SENTINEL, ROOTS
    from subtitle_files import Media
    from subtitle_language import selected_jobs
    import subtitle_regenerate
    import subtitle_speech
    from subtitle_worker import Config

    media = Media(ROOTS, MEDIA_SENTINEL)
    config = Config.from_env()
    little_speech = None
    if getattr(args, 'little_speech', False):
        if not config.min_speech_seconds:
            raise ValueError('Set AUTOMATION_SUBTITLE_MIN_SPEECH_SECONDS above 0 to select videos by speech')
        subtitle_speech.detector()

        @cache
        def little_speech(video, signature):
            measured = subtitle_speech.measure_video(media, video, config.max_duration)
            return subtitle_speech.little(measured, config.min_speech_seconds)

    file_ids = args.file_id or [file_id for file_id, *_ in selected_jobs(db)]

    def action(db, file_id, **options):
        if args.action == 'restore-caption':
            return subtitle_regenerate.restore(db, media, file_id, **options)
        if args.action == 'remove-caption':
            return subtitle_regenerate.remove(db, media, file_id, little_speech=little_speech, **options)
        return subtitle_regenerate.regenerate(db, media, config.caption_policy, file_id, **options)

    if not args.apply:
        print('Dry run. Nothing was changed.')
    for file_id, result in subtitle_regenerate.run(db, db_path, file_ids, action,
                                                   apply=args.apply, destination=args.backup):
        print(f'file_id={file_id} {result}', flush=True)


def main(argv=None, *, db_path=Path('/config/state.db')):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('status')
    queue = actions.add_parser('queue', help='show job counts for new imports and backfill')
    queue.add_argument('--timing', action='store_true', help='show subtitle backfill cooldown timing')
    jobs = actions.add_parser('jobs', help='list subtitle jobs by status or detected language')
    jobs.add_argument('--status', choices=('pending', 'running', 'finished', 'failed', 'skipped'))
    jobs.add_argument('--language', type=str.lower, help='match a stored detected language code')
    jobs.add_argument('--backfill-only', action='store_true')
    jobs.add_argument('--scene-ids', action='store_true', help='look up matching scene IDs in Stash')
    actions.add_parser('pause').add_argument('scope', choices=('backfill', 'all'))
    actions.add_parser('resume')
    requeue = actions.add_parser('requeue', help='preview or reset selected failed or skipped jobs')
    requeue.add_argument('--status', choices=('failed', 'skipped'))
    requeue.add_argument('--reason', help='match a recorded skip reason or exact error')
    requeue.add_argument('--file-id', action='append', default=[])
    requeue.add_argument('--backfill-only', action='store_true')
    requeue.add_argument('--apply', action='store_true')
    requeue.add_argument('--backup', type=Path, help='optional path for the pre-change backup')
    check = actions.add_parser('check-language', help='sample finished videos again without changing anything')
    check.add_argument('--language', type=str.lower, help='match a stored detected language code')
    check.add_argument('--file-id', action='append', default=[])
    check.add_argument('--limit', type=int, help='check at most this many videos')
    speech = actions.add_parser('check-speech', help='measure speech in finished videos without changing anything')
    speech.add_argument('--language', type=str.lower, help='match a stored detected language code')
    speech.add_argument('--file-id', action='append', default=[])
    speech.add_argument('--all', action='store_true', help='check every finished video')
    speech.add_argument('--limit', type=int, help='check at most this many videos')
    replacing = ('regenerate', 'remove-caption', 'restore-caption')
    for name, summary in (('regenerate', 'preview or replace selected generated captions'),
                          ('remove-caption', 'preview or remove selected generated captions'),
                          ('restore-caption', 'preview or put back a replaced or removed caption')):
        command = actions.add_parser(name, help=summary)
        command.add_argument('--file-id', action='append', required=name != 'remove-caption')
        if name == 'remove-caption':
            command.add_argument('--little-speech', action='store_true',
                                 help='measure speech and select only videos under the cutoff')
        command.add_argument('--apply', action='store_true')
        command.add_argument('--backup', type=Path, help='optional path for the pre-change backup')
    audit = actions.add_parser('audit-embedded', help='inspect listed historical skips for extractable tracks')
    audit.add_argument('--file-id', action='append', default=[])
    args = parser.parse_args(argv)
    if args.action == 'jobs' and not (args.status or args.language):
        jobs.error('provide --status or --language')
    if args.action == 'check-speech':
        if not (args.language or args.file_id or args.all):
            speech.error('provide --language, --file-id or --all')
        if args.limit is not None and args.limit < 1:
            speech.error('--limit must be at least 1')
    if args.action == 'check-language':
        if not (args.language or args.file_id):
            check.error('provide --language or --file-id')
        if args.limit is not None and args.limit < 1:
            check.error('--limit must be at least 1')
    if args.action == 'requeue':
        if not (args.status or args.reason or args.file_id):
            requeue.error('provide --status, --reason, or --file-id')
        if args.backup and not args.apply:
            requeue.error('--backup requires --apply')
    if args.action == 'remove-caption' and not (args.file_id or args.little_speech):
        parser.error('provide --file-id or --little-speech')
    if args.action in replacing and args.backup and not args.apply:
        parser.error('--backup requires --apply')
    write = args.action in ('pause', 'resume') or (
        args.action in ('requeue', *replacing) and args.apply)
    mode = 'rw' if write else 'ro'
    try:
        with closing(sqlite3.connect(f'{db_path.resolve().as_uri()}?mode={mode}', uri=True, timeout=5)) as db:
            if args.action == 'queue':
                report_queue(db, timing=args.timing)
                return
            if args.action == 'jobs':
                report_jobs(db, status=args.status, language=args.language,
                            backfill_only=args.backfill_only, scene_ids=args.scene_ids)
                return
            if args.action == 'requeue':
                selection = dict(status=args.status, reason=args.reason, file_ids=args.file_id,
                                 backfill_only=args.backfill_only)
                if args.apply:
                    rows, backup = subtitle_requeue.apply_requeue(db, db_path, destination=args.backup, **selection)
                    print(f'Requeued {len(rows)} subtitle jobs.')
                    if backup:
                        print(f'SQLite backup saved to {backup}')
                else:
                    rows = subtitle_requeue.candidates(db, **selection)
                    print(f'Dry run. {len(rows)} jobs eligible for requeue.')
                for file_id, status in rows:
                    print(f'file_id={file_id} previous_status={status}')
                return
            if args.action in replacing:
                replace_captions(db, db_path, args)
                return
            if args.action == 'check-speech':
                check_speech(db, language=args.language, file_ids=args.file_id, limit=args.limit)
                return
            if args.action == 'check-language':
                check_languages(db, language=args.language, file_ids=args.file_id, limit=args.limit)
                return
            if args.action == 'audit-embedded':
                from automation import MEDIA_SENTINEL, ROOTS
                from subtitle_files import Media
                from subtitle_tracks import CaptionPolicy

                media = Media(ROOTS, MEDIA_SENTINEL)
                for file_id, finding in subtitle_requeue.audit_embedded(
                    db, media, CaptionPolicy.from_env(), file_ids=args.file_id,
                ):
                    print(f'file_id={file_id} {finding}')
                return
            if args.action == 'pause':
                subtitle_queue.set_pause(db, args.scope)
            elif args.action == 'resume':
                subtitle_queue.set_pause(db, 'none')
            report(db, time.time())
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        raise SystemExit(f'Subtitle maintenance could not read or update the queue. {exc}') from exc


if __name__ == '__main__':
    main()
