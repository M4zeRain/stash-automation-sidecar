"""Stash automation: watch, scan, pHash, Identify, and maintenance.

Maintains the v3.2 SQLite schema and original baseline. Actual Stash writes
require AUTOMATION_APPLY=1; cleaning needs a separate explicit opt-in.
Never delete underlying media files directly.
"""
import json
import logging
import os
import signal
import sqlite3
import threading
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
from pathlib import Path

import requests
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

import directory_cleanup
import directory_reports
import folder_review
import healthcheck
from stash_tasks import queue
import status_api
import subtitle_queue
import subtitle_files
import subtitle_moves
import subtitle_worker

VERSION = '4.14.1'
MAINTENANCE_TARGETS = {
    'backup': 'database',
    'scan_roots': 'roots',
    'generate_all': 'library',
    'clean_roots': 'roots',
    'clean_generated': 'library',
    'optimize': 'database',
    'autotag': 'library',
}


def parse_media_roots(value):
    roots = tuple(dict.fromkeys(Path(path) for path in value.split(os.pathsep)))
    if any(not root.is_absolute() or root == Path('/') or '..' in root.parts for root in roots):
        raise ValueError('AUTOMATION_MEDIA_ROOTS must list absolute media directories below /')
    return roots


def parse_maintenance_schedule(value):
    schedule = json.loads(value)
    if not isinstance(schedule, list):
        raise ValueError('AUTOMATION_MAINTENANCE_SCHEDULE must be a JSON array')
    entries = []
    names = set()
    for entry in schedule:
        if not isinstance(entry, dict) or set(entry) - {'name', 'job', 'at', 'weekdays'}:
            raise ValueError('Maintenance entries accept name, job, at and optional weekdays')
        name = entry.get('name')
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError('Maintenance schedule entries require unique, nonempty names')
        try:
            kind = entry['job']
            target = MAINTENANCE_TARGETS[kind]
            at = datetime.strptime(entry['at'], '%H:%M').time()
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError('Maintenance entries require a supported job and an HH:MM start time') from exc
        days = entry.get('weekdays')
        if days is not None and (not isinstance(days, list) or not days
                                 or any(type(day) is not int or day not in range(7) for day in days)):
            raise ValueError('Maintenance weekdays must use integers 0 through 6, starting on Monday')
        entries.append((name, days, at.hour, at.minute, kind, target))
        names.add(name)
    return tuple(entries)


URL = os.getenv('STASH_URL', 'http://stash:9999/graphql')
APPLY = os.getenv('AUTOMATION_APPLY', '0') == '1'
CLEAN_MODE = os.getenv('AUTOMATION_CLEAN_MODE', 'off').lower()
if CLEAN_MODE not in ('off', 'dry-run', 'apply'):
    raise ValueError('AUTOMATION_CLEAN_MODE must be off, dry-run or apply')
# Generated-content cleanup is independently controlled; default remains off.
GENERATED_CLEAN_MODE = os.getenv('AUTOMATION_GENERATED_CLEAN_MODE', 'off').lower()
if GENERATED_CLEAN_MODE not in ('off', 'dry-run', 'apply'):
    raise ValueError('AUTOMATION_GENERATED_CLEAN_MODE must be off, dry-run or apply')
MAINTENANCE = os.getenv('AUTOMATION_MAINTENANCE', '0') == '1'
WEEKLY_GENERATE = os.getenv('AUTOMATION_WEEKLY_GENERATE', '0') == '1'
EMPTY_DIRECTORY_CLEANUP = os.getenv('AUTOMATION_EMPTY_DIRECTORY_CLEANUP', '0') == '1'
DIRECTORY_REPORTS_ENABLED = os.getenv('AUTOMATION_DIRECTORY_REPORTS', '0') == '1'
LEFTOVER_DELETE_ROOTS = os.getenv('AUTOMATION_LEFTOVER_DELETE_ROOTS', '')
LEFTOVER_DELETE_WAIT = os.getenv('AUTOMATION_LEFTOVER_DELETE_WAIT_SECONDS', '')
SUBTITLES_ENABLED = os.getenv('AUTOMATION_SUBTITLES', '0') == '1'
SUBTITLE_BACKFILL = os.getenv('AUTOMATION_SUBTITLE_BACKFILL', '0') == '1'
SUBTITLE_EXTRACTION = os.getenv('AUTOMATION_SUBTITLE_EXTRACT_EMBEDDED', '0').strip().lower() in ('1', 'true')
ROOTS = parse_media_roots(os.getenv('AUTOMATION_MEDIA_ROOTS', '/media/library'))
MEDIA_SENTINEL = Path(os.getenv('AUTOMATION_MEDIA_SENTINEL', str(ROOTS[0] / '.stash-automation-volume-ok')))
LOCAL_TZ = ZoneInfo(os.getenv('AUTOMATION_TZ', 'UTC'))
MAINTENANCE_SCHEDULE = parse_maintenance_schedule(os.getenv('AUTOMATION_MAINTENANCE_SCHEDULE', '[]')) if MAINTENANCE else ()
DB_PATH = Path('/config/state.db')
KEY_PATH = Path('/run/secrets/stash_api_key')
EXTENSIONS = subtitle_files.VIDEO_EXTENSIONS | {'.mp3', '.jpg', '.jpeg', '.png', '.webp'}
POLL = 15
STABLE = 120
RECONCILE = 60
STARTUP_RETRY = 15
FULL_SCAN_INTERVAL = int(os.getenv('AUTOMATION_RESCAN_SECONDS', '21600'))
CLEAN_DELAY = 300
BACKUP_RETRY_WAITS = (900, 3600)  # Few tries: a failed backup can leave a full copy beside Stash's database.
log = logging.getLogger('stash-automation')
identify_warned = False
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
stop = threading.Event()
changes = {}
dir_changes = {}
lock = threading.Lock()
heartbeat = None

SCENES = '''query($filter: FindFilterType) { findScenes(filter:$filter) { count scenes { id created_at files { path } } } }'''
SCENES_WITH_SUBTITLE_FILES = '''query($filter: FindFilterType) {
    findScenes(filter:$filter) { count scenes { id created_at files { id path created_at mod_time size } } }
}'''
IDENTIFY_CONFIG = '''query { configuration { defaults { identify { options { fieldOptions { field strategy createMissing } setCoverImage setOrganized includeMalePerformers performerGenders skipMultipleMatches skipMultipleMatchTag skipSingleNamePerformers skipSingleNamePerformerTag } sources { source { stash_box_endpoint scraper_id } options { fieldOptions { field strategy createMissing } setCoverImage setOrganized includeMalePerformers performerGenders skipMultipleMatches skipMultipleMatchTag skipSingleNamePerformers skipSingleNamePerformerTag } } } } } } '''
JOBS = '''query { jobQueue { id status description } }'''
JOB = '''query($input:FindJobInput!) { findJob(input:$input) { id status description error } }'''
SCAN = '''mutation($input:ScanMetadataInput!) { metadataScan(input:$input) }'''
IDENTIFY = '''mutation($input:IdentifyMetadataInput!) { metadataIdentify(input:$input) }'''
GENERATE = '''mutation($input:GenerateMetadataInput!) { metadataGenerate(input:$input) }'''
FILE_HASHES = '''query($id: ID!) { findScene(id:$id) { id files { fingerprints { type } } } }'''
AUTO_TAG = '''mutation($input:AutoTagMetadataInput!) { metadataAutoTag(input:$input) }'''
CLEAN_METADATA = '''mutation($input:CleanMetadataInput!) { metadataClean(input:$input) }'''
CLEAN_GENERATED = '''mutation($input:CleanGeneratedInput!) { metadataCleanGenerated(input:$input) }'''
OPTIMIZE = '''mutation { optimiseDatabase }'''
BACKUP = '''mutation($input:BackupDatabaseInput!) { backupDatabase(input:$input) }'''
LIBRARY_PATHS = '''query { configuration { general { stashes { path } } } }'''
SCAN_CONFIG = '''query { configuration { defaults { scan { rescan scanGenerateCovers scanGeneratePreviews scanGenerateImagePreviews scanGenerateSprites scanGeneratePhashes scanGenerateImagePhashes scanGenerateThumbnails scanGenerateClipPreviews } } } }'''
CAPTION_SCAN_OPTIONS = {
    'rescan': False,
    'scanGenerateCovers': False,
    'scanGeneratePreviews': False,
    'scanGenerateImagePreviews': False,
    'scanGenerateSprites': False,
    'scanGeneratePhashes': False,
    'scanGenerateImagePhashes': False,
    'scanGenerateThumbnails': False,
    'scanGenerateClipPreviews': False,
}


class NotGraphQL(RuntimeError):
    pass


def explain(error):
    """Describe a common setup or connection problem, or return None for anything unexpected."""
    if isinstance(error, OSError) and error.filename == str(KEY_PATH):
        return f'Cannot read the Stash API key from {KEY_PATH}. Check the secret in your Compose file'
    status = error.response.status_code if isinstance(error, requests.HTTPError) else None
    if status in (401, 403):
        return 'Stash rejected the API key. Copy it again from Settings > Security in Stash'
    if status == 404 or isinstance(error, NotGraphQL):
        return f'{URL} is not the Stash GraphQL API. STASH_URL must end in /graphql'
    if status is not None:
        return f'Stash answered with HTTP {status}'
    if isinstance(error, (requests.ConnectionError, requests.Timeout)):
        address = urlsplit(URL)
        if 'NameResolutionError' in str(error):
            return (f'Cannot reach Stash at {URL}: no container named {address.hostname} was found. Check the name '
                    'in STASH_URL, and that both containers share a Docker network')
        if 'Connection refused' in str(error):
            port = address.port or (443 if address.scheme == 'https' else 80)
            return (f'Cannot reach Stash at {URL}: nothing answers on port {port}. Check that Stash has started, and '
                    'that STASH_URL has the port Stash uses inside its container')
        return (f'Cannot reach Stash at {URL}. Check that Stash is running, that STASH_URL is right, '
                'and that both containers share a Docker network')
    return None


def gql(query, variables=None):
    if heartbeat is not None:
        heartbeat.record()
    key = KEY_PATH.read_text().strip()
    r = requests.post(URL, json={'query': query, 'variables': variables or {}}, headers={'ApiKey': key}, timeout=(300 if 'backupDatabase' in query else 45))
    try:
        data = r.json()
    except ValueError:
        r.raise_for_status()
        raise NotGraphQL('Stash returned a non-JSON response')
    # GraphQL validation errors often produce HTTP 400 with useful details.
    if data.get('errors'):
        raise RuntimeError('Stash GraphQL error: ' + str(data['errors']))
    r.raise_for_status()
    if not isinstance(data.get('data'), dict):
        raise RuntimeError('Stash GraphQL response has no data')
    return data['data']


def has_phash(scene_id):
    """Read pHash status from Stash, not our own cached scene data. None means Stash has no such scene."""
    scene = gql(FILE_HASHES, {'id': str(scene_id)})['findScene']
    if not scene:
        return None
    return any(fp.get('type', '').lower() == 'phash'
               for file in scene.get('files') or []
               for fp in file.get('fingerprints') or [])


def scan_input(target):
    """Honor saved scan options and explicitly require video pHashes."""
    defaults = gql(SCAN_CONFIG)['configuration']['defaults'].get('scan') or {}
    options = {k: v for k, v in defaults.items() if v is not None}
    options.update({'paths': [target], 'scanGeneratePhashes': True})
    return options


def database():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('CREATE TABLE IF NOT EXISTS scenes (id TEXT PRIMARY KEY, path TEXT NOT NULL, first_seen TEXT NOT NULL, status TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS tasks (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL, job_id TEXT, status TEXT NOT NULL, updated_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, UNIQUE(kind,target))')
    if 'dirty' not in {row[1] for row in db.execute('PRAGMA table_info(tasks)')}:
        db.execute('ALTER TABLE tasks ADD COLUMN dirty INTEGER NOT NULL DEFAULT 0')
    if SUBTITLES_ENABLED:
        subtitle_queue.initialize(db)
    db.commit()
    return db


def monitored(path):
    return any(path == str(root) or path.startswith(str(root) + '/') for root in ROOTS)


def task_folder(path):
    """Return the folder for a Stash task, or the nearest one above it whose name is valid text."""
    path = Path(path)
    while not subtitle_files.valid_text(path):
        path = path.parent
    return str(path)


def media_file(path):
    p = Path(path)
    return monitored(path) and not p.name.startswith('.') and p.suffix.lower() in EXTENSIONS


def all_scenes(query=SCENES):
    page = 1
    while True:
        result = gql(query, {'filter': {'page': page, 'per_page': 100}})['findScenes']
        yield from result['scenes']
        if page * 100 >= result['count'] or not result['scenes']:
            break
        page += 1


def queue_caption_scans(db):
    if not (SUBTITLES_ENABLED and APPLY and subtitle_files.Media(ROOTS, MEDIA_SENTINEL).available()):
        return
    rows = db.execute('''
        SELECT caption_path FROM subtitle_outputs WHERE published=1 AND scan_pending=1 ORDER BY caption_path LIMIT 100
    ''').fetchall()
    with db:
        for (caption,) in rows:
            queue(db, 'caption_scan', str(Path(caption).parent), commit=False)
            db.execute('UPDATE subtitle_outputs SET scan_pending=0 WHERE caption_path=?', (caption,))


def note_subtitle_removal(db, path, *, directory=False):
    if SUBTITLES_ENABLED and APPLY and subtitle_files.valid_text(path):
        try:
            subtitle_files.mark_cleanup_due(db, path, directory=directory)
        except sqlite3.Error:
            log.exception('Could not prioritize generated subtitle cleanup for %s', path)


def reconcile(db):
    subtitle_discovery = (
        SUBTITLES_ENABLED and MEDIA_SENTINEL.is_file() and all(root.is_dir() for root in ROOTS)
    )
    if subtitle_discovery:
        try:
            scenes = list(all_scenes(SCENES_WITH_SUBTITLE_FILES))
        except Exception as error:
            if explain(error):
                raise
            log.exception('Could not fetch subtitle file details; using normal scene reconciliation')
            scenes = list(all_scenes())
            subtitle_discovery = False
    else:
        scenes = list(all_scenes())
    initial = db.execute("SELECT 1 FROM settings WHERE key='baseline_complete'").fetchone() is None
    now = datetime.now(timezone.utc).isoformat()
    added = 0
    for scene in scenes:
        paths = [f['path'] for f in scene.get('files') or [] if monitored(f['path'])]
        if not paths:
            continue
        path = paths[0]
        existing = db.execute('SELECT status FROM scenes WHERE id=?', (scene['id'],)).fetchone()
        if existing:
            db.execute('UPDATE scenes SET path=? WHERE id=?', (path, scene['id']))
            continue
        db.execute('INSERT INTO scenes(id,path,first_seen,status) VALUES(?,?,?,?)', (scene['id'], path, now, 'baseline' if initial else 'pending'))
        added += 1
        if not initial:
            log.info('New scene %s: %s', scene['id'], path)
    if initial:
        db.execute("INSERT INTO settings(key,value) VALUES('baseline_complete',?)", (now,))
    db.commit()
    if initial:
        log.info('Baseline complete: %d scenes', added)
    elif added:
        log.info('Discovered %d new scenes', added)

    if subtitle_discovery:
        try:
            subtitle_queue.discover(db, scenes, ROOTS, now=time.time(), backfill=SUBTITLE_BACKFILL,
                                    several_languages=SUBTITLE_EXTRACTION)
        except Exception:
            log.exception('Subtitle discovery failed; Stash jobs can still proceed')


def note(path, action):
    if not media_file(path):
        return
    with lock:
        changes[path] = {'action': action, 'last': time.monotonic(), 'signature': None, 'stable': None}


def note_directory(path, action):
    if not monitored(path) or any(path == str(root) for root in ROOTS):
        return
    with lock:
        dir_changes[path] = {'action': action, 'last': time.monotonic()}


class Handler(FileSystemEventHandler):
    def __init__(self, reports=None, moves=None):
        self.reports = reports
        self.moves = moves

    def report_parent(self, path, *, removed=False):
        if self.reports is not None and path:
            self.reports.note(Path(path).parent, media_removed=removed and media_file(path))

    def on_created(self, event):
        self.report_parent(event.src_path)
        if event.is_directory:
            if self.reports is not None:
                self.reports.note(event.src_path, reset=True)
            note_directory(event.src_path, 'changed')
        else:
            note(event.src_path, 'changed')

    def on_modified(self, event):
        if not event.is_directory:
            if not media_file(event.src_path):
                self.report_parent(event.src_path)
            note(event.src_path, 'changed')

    def on_deleted(self, event):
        self.report_parent(event.src_path, removed=not event.is_directory and not event.is_synthetic)
        if event.is_directory:
            if self.reports is not None:
                self.reports.note(event.src_path, reset=True)
                if self.reports.own_removal(event.src_path):
                    return
            note_directory(event.src_path, 'deleted')
        else:
            note(event.src_path, 'deleted')

    def on_moved(self, event):
        src, dest = event.src_path, event.dest_path
        if self.moves is not None and not event.is_synthetic:
            self.moves.note(src, dest, directory=event.is_directory)
        self.report_parent(src, removed=not event.is_directory and not event.is_synthetic)
        self.report_parent(dest)
        if event.is_directory:
            if self.reports is not None:
                self.reports.note(src, reset=True)
                self.reports.note(dest, reset=True)
            # inotify may only report the directory rename, not its contained files.
            if monitored(dest):
                note_directory(dest, 'changed')
            if monitored(src) and not monitored(dest):
                note_directory(src, 'deleted')
            return
        if media_file(dest):
            note(dest, 'changed')
        if media_file(src) and (not monitored(dest) or not media_file(dest)):
            note(src, 'deleted')
        # File moves inside monitored roots are covered by a scan of destination.


def stable_events(db):
    now = time.monotonic()
    ready = []
    with lock:
        for path, entry in list(changes.items()):
            if now - entry['last'] < POLL:
                continue
            if entry['action'] == 'deleted':
                ready.append((path, 'deleted'))
                del changes[path]
                continue
            try:
                st = os.stat(path)
            except (FileNotFoundError, NotADirectoryError):
                ready.append((path, 'deleted'))
                del changes[path]
                continue
            sig = (st.st_size, st.st_mtime_ns)
            if sig != entry['signature']:
                entry['signature'], entry['stable'] = sig, now
            elif now - entry['stable'] >= STABLE:
                ready.append((path, 'changed'))
                del changes[path]
    for path, action in ready:
        if action == 'changed':
            folder = task_folder(Path(path).parent)
            queue(db, 'scan', folder)
            log.info('Stable media: %s; queued scan %s', path, folder)
        else:
            # Clean only the affected parent directory, never the whole library.
            parent = task_folder(Path(path).parent)
            queue(db, 'clean', parent)
            note_subtitle_removal(db, path)
            log.info('Removed media: %s; queued cleanup of %s', path, parent)


def stable_directories(db):
    """Watch directory-level moves, which may have no individual file events."""
    now = time.monotonic()
    with lock:
        candidates = [(path, item.copy()) for path, item in dir_changes.items()
                      if now - item['last'] >= STABLE]
    for path, item in candidates:
        if item['action'] == 'deleted' or not Path(path).exists():
            action = 'deleted'
        else:
            # A newly moved folder might contain a whole torrent. Do not scan
            # until all media inside have settled; for an empty folder, do nothing.
            found = False
            ready = True
            for parent, _dirs, filenames in os.walk(path):
                for filename in filenames:
                    child = os.path.join(parent, filename)
                    if media_file(child):
                        found = True
                        if not file_stable(child):
                            ready = False
                            break
                if not ready:
                    break
            if not ready:
                continue
            action = 'changed' if found else 'empty'
        with lock:
            if dir_changes.get(path) != item:
                continue
            del dir_changes[path]
        if action == 'changed':
            queue(db, 'scan', task_folder(path))
            log.info('Stable imported directory: %s; queued scan', path)
        elif action == 'deleted':
            parent = task_folder(Path(path).parent)
            queue(db, 'clean', parent)
            note_subtitle_removal(db, path, directory=True)
            log.info('Removed media directory: %s; queued cleanup of %s', path, parent)


def file_stable(path):
    try:
        st = os.stat(path)
        return st.st_size > 0 and time.time() - st.st_mtime >= STABLE
    except OSError:
        return False


def update_task(db, rowid, status, jobid=None, attempts=None):
    if attempts is None:
        db.execute('UPDATE tasks SET status=?,job_id=?,updated_at=? WHERE id=?', (status, jobid, time.time(), rowid))
    else:
        db.execute('UPDATE tasks SET status=?,job_id=?,updated_at=?,attempts=? WHERE id=?', (status, jobid, time.time(), attempts, rowid))
    db.commit()


def cleanup_safe(target, real_delete):
    """Refuse unsafe clean operations (e.g., missing media disk)."""
    if not monitored(target) or target in ('library', '/media'):
        raise RuntimeError(f'Unsafe cleanup scope: {target}')
    if not all(root.is_dir() for root in ROOTS):
        raise RuntimeError('Monitored media root missing; cleanup refused')
    if not Path(target).is_dir():
        raise RuntimeError(f'Cleanup target is not an accessible directory: {target}')
    if real_delete and not MEDIA_SENTINEL.is_file():
        raise RuntimeError(f'Media sentinel missing: {MEDIA_SENTINEL}; cleanup refused')


def legacy_cleanup_tasks(db):
    """Never execute v3.2's unscoped 'library' cleanup task."""
    result = db.execute("UPDATE tasks SET status='held',job_id=NULL WHERE kind='clean' AND target='library' AND status IN ('pending','held','failed','cancelled')")
    db.commit()
    if result.rowcount:
        log.warning('Held %s legacy global cleanup task(s); no unscoped cleaning allowed', result.rowcount)


def schedule_maintenance(db):
    """Local-time scheduler. At most one enqueue per named task and date.

    Only enqueues within 45 minutes of due time, including after a restart.
    Job execution remains serialized by advance() and the Stash job queue.
    """
    if not (APPLY and MAINTENANCE):
        return
    now = datetime.now(LOCAL_TZ)
    for name, days, hour, minute, kind, target in MAINTENANCE_SCHEDULE:
        when = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if when > now:
            when -= timedelta(days=1)
        if days is not None and when.weekday() not in days:
            continue
        if now >= when + timedelta(minutes=45):
            continue
        marker = f'maintenance:{name}:{when.date().isoformat()}'
        if db.execute('SELECT 1 FROM settings WHERE key=?', (marker,)).fetchone():
            continue
        # Schedule only Stash API actions; the filesystem is never deleted.
        if kind == 'scan_roots':
            for root in ROOTS:
                queue(db, 'scan', str(root))
        elif kind == 'generate_all' and not WEEKLY_GENERATE:
            log.info('Weekly bulk generation skipped; enable AUTOMATION_WEEKLY_GENERATE=1 if required')
        elif kind == 'clean_roots':
            if CLEAN_MODE != 'off':
                for root in ROOTS:
                    queue(db, 'clean', str(root))
            else:
                log.info('Weekly cleanup skipped because CLEAN_MODE=off')
        elif kind == 'clean_generated' and GENERATED_CLEAN_MODE == 'off':
            log.info('Generated-file cleanup skipped because GENERATED_CLEAN_MODE=off')
        else:
            queue(db, kind, target)
        db.execute('INSERT INTO settings(key,value) VALUES(?,?)', (marker, now.isoformat()))
        db.commit()
        log.info('Maintenance scheduled: %s', name)


def retry_task(db, rowid, *, charged_attempt=None):
    with db:
        db.execute('''
            UPDATE tasks SET status=CASE WHEN dirty=1 OR COALESCE(?, attempts) < 4 THEN 'pending' ELSE 'failed' END,
                attempts=CASE WHEN dirty=1 THEN 0 ELSE COALESCE(?, attempts) END,
                job_id=NULL, updated_at=?, dirty=0 WHERE id=?
        ''', (charged_attempt, charged_attempt, time.time(), rowid))


def back_up_database(db, rowid, attempts):
    """Unlike mutations that start a job, backupDatabase answers when it is done. The answer is a path, not a job ID."""
    attempts += 1
    try:
        gql(BACKUP, {'input': {'download': False, 'includeBlobs': False}})
    except requests.Timeout:
        update_task(db, rowid, 'failed', None, attempts)
        log.error('Stash did not finish the database backup in time. It may still be writing it, so the backup is not '
                  'repeated before its next scheduled time')
        return
    except (RuntimeError, requests.RequestException) as error:
        retry = attempts <= len(BACKUP_RETRY_WAITS)
        update_task(db, rowid, 'pending' if retry else 'failed', None, attempts)
        log.error('Stash database backup failed: %s. Check the free space and permissions of the backup directory set in '
                  'Stash, and delete unfinished copies beside the Stash database. %s', error,
                  f'Trying again in {BACKUP_RETRY_WAITS[attempts - 1] // 60} minutes' if retry
                  else 'Giving up until the next scheduled backup')
        return
    update_task(db, rowid, 'finished', None, attempts)
    log.info('Stash database backup completed (stored in Stash-configured backup directory)')


def recover_task(db, rowid, kind, target, *, charged_attempt=None):
    """Stash lost track of a job, usually because it restarted. Submit it again, up to four times in all."""
    if kind not in ('scan', 'caption_scan', 'clean', 'generate', 'identify'):
        update_task(db, rowid, 'failed')
        log.warning('Stash has no record of the %s job; it waits for its next scheduled time', kind)
        return
    retry_task(db, rowid, charged_attempt=charged_attempt)
    if db.execute('SELECT status FROM tasks WHERE id=?', (rowid,)).fetchone()[0] == 'pending':
        log.warning('Stash has no record of the %s job for %s; submitting it again', kind, target)
        return
    if kind in ('generate', 'identify'):
        settle_scene(db, kind, target)
    log.error('Stash lost the %s job for %s several times; giving up', kind, target)


def settle_scene(db, kind, target):
    """Stop working on a new scene. While it is pending, its job is queued again every minute."""
    db.execute('UPDATE scenes SET status=? WHERE id=?',
               ('phash_missing' if kind == 'generate' else 'attempted', target))
    db.commit()


def end_scene_job(db, rowid, kind, target, status, jobid):
    """Someone who cancels a job in Stash wants it to stay cancelled. A failed job gets four tries in all."""
    if status == 'CANCELLED':
        update_task(db, rowid, 'cancelled', jobid)
        log.info('The %s job for scene %s was cancelled in Stash; not submitting it again', kind, target)
    else:
        retry_task(db, rowid)
        if db.execute('SELECT status FROM tasks WHERE id=?', (rowid,)).fetchone()[0] == 'pending':
            return
        log.error('The %s job for scene %s failed several times; giving up', kind, target)
    settle_scene(db, kind, target)


def release_lost_tasks(db):
    """Version 4.11 and earlier left a lost job as 'unknown', which nothing ever picked up again."""
    for row in db.execute("SELECT id,kind,target FROM tasks WHERE status='unknown'").fetchall():
        recover_task(db, *row)


def queue_new_scenes(db):
    for (scene_id,) in db.execute("SELECT id FROM scenes WHERE status='pending'").fetchall():
        phash = has_phash(scene_id)
        if phash is None:
            with db:
                db.execute("UPDATE scenes SET status='removed' WHERE id=?", (scene_id,))
                db.execute("UPDATE tasks SET status='finished' WHERE kind IN ('generate','identify') AND target=? "
                           "AND status='pending'", (scene_id,))
            log.info('Scene %s is no longer in Stash; it will not be identified', scene_id)
        else:
            queue(db, 'identify' if phash else 'generate', scene_id)


def identify_settings():
    """The Identify defaults saved in Stash, or None. Stash has none until someone saves them."""
    global identify_warned
    settings = gql(IDENTIFY_CONFIG)['configuration']['defaults']['identify']
    if settings and settings.get('sources'):
        identify_warned = False
        return settings
    if not identify_warned:
        identify_warned = True
        log.warning('Stash has no default Identify sources, so new scenes wait to be identified. In Stash, turn on '
                    'Advanced mode in Settings, open Tasks > Identify, choose the sources, and select Set as default')
    return None


def next_task(db, *, identify=True):
    """The first pending task that can start now. One that has to wait must not hold up the others."""
    rows = db.execute('''
        SELECT id,kind,target,attempts,updated_at FROM tasks WHERE status='pending'
        AND (kind != 'caption_scan' OR (? AND (attempts=0 OR updated_at + min(900, 30 * (1 << attempts)) <= ?)))
        ORDER BY CASE kind WHEN 'scan' THEN 0 WHEN 'generate' THEN 1 WHEN 'identify' THEN 2 WHEN 'backup' THEN 3
            WHEN 'caption_scan' THEN 5 ELSE 4 END,updated_at
    ''', (SUBTITLES_ENABLED and APPLY, time.time())).fetchall()
    for row in rows:
        _, kind, target, attempts, updated = row
        if kind == 'identify' and not identify:
            continue
        if kind in ('generate', 'identify'):
            scene = db.execute('SELECT path FROM scenes WHERE id=?', (target,)).fetchone()
            if not scene or not file_stable(scene[0]):
                continue
        elif kind == 'clean' and CLEAN_MODE != 'off' and time.time() - updated < CLEAN_DELAY:
            continue
        elif kind == 'backup' and attempts and time.time() - updated < BACKUP_RETRY_WAITS[attempts - 1]:
            continue
        return row
    return None


def advance(db):
    active = gql(JOBS)['jobQueue'] or []
    for row in db.execute("SELECT id,kind,target,job_id FROM tasks WHERE status='running'").fetchall():
        rowid, kind, target, jobid = row
        result = gql(JOB, {'input': {'id': str(jobid)}})['findJob']
        if result is None:
            recover_task(db, rowid, kind, target)
        elif result['status'] == 'FINISHED':
            dirty = db.execute('SELECT dirty FROM tasks WHERE id=?', (rowid,)).fetchone()[0]
            if kind in ('scan', 'caption_scan') and dirty:
                db.execute("UPDATE tasks SET status='pending',job_id=NULL,updated_at=?,dirty=0 WHERE id=?", (time.time(), rowid))
                if kind == 'caption_scan':
                    db.execute('UPDATE tasks SET attempts=0 WHERE id=?', (rowid,))
                db.commit()
                log.info('Finished scan job %s; newer changes queued another scan for %s', jobid, target)
            else:
                update_task(db, rowid, 'finished', jobid)
                if kind == 'generate':
                    if has_phash(target):
                        queue(db, 'identify', target)
                        log.info('Generated pHash for scene %s; identification queued', target)
                    else:
                        db.execute("UPDATE scenes SET status='phash_missing' WHERE id=?", (target,))
                        db.commit()
                        log.warning('Generate job %s finished but scene %s still has no pHash; manual review required', jobid, target)
                if kind == 'identify':
                    db.execute("UPDATE scenes SET status='attempted' WHERE id=?", (target,))
                    db.commit()
                    log.info('Identify attempt completed for scene %s; job completion does not guarantee a match', target)
                log.info('Finished %s job %s for %s', kind, jobid, target)
        elif result['status'] in ('FAILED', 'CANCELLED'):
            log.error('%s %s job %s: %s', result['status'].capitalize(), kind, jobid, result.get('error'))
            if kind == 'caption_scan':
                retry_task(db, rowid)
            elif kind in ('generate', 'identify'):
                end_scene_job(db, rowid, kind, target, result['status'], jobid)
            else:
                update_task(db, rowid, 'failed', jobid)
    if active or db.execute("SELECT 1 FROM tasks WHERE status='running'").fetchone():
        return
    row = next_task(db)
    settings = None
    if row is not None and row[1] == 'identify':
        settings = identify_settings()
        if settings is None:
            row = next_task(db, identify=False)
    if row is None:
        return
    rowid, kind, target, attempts, _ = row
    if kind == 'scan' and not Path(target).is_dir():
        update_task(db, rowid, 'finished')
        return
    if kind in ('identify', 'generate'):
        if kind == 'generate' and has_phash(target):
            update_task(db, rowid, 'finished')
            queue(db, 'identify', target)
            log.info('Scene %s already has pHash; skipping generation', target)
            return
        elif kind == 'identify' and not has_phash(target):
            previous = db.execute("SELECT status FROM tasks WHERE kind='generate' AND target=?", (target,)).fetchone()
            if previous and previous[0] in ('finished', 'failed'):
                db.execute("UPDATE scenes SET status='phash_missing' WHERE id=?", (target,))
                db.commit()
                update_task(db, rowid, 'held')
                log.warning('Identification held: scene %s lacks pHash after generation attempt', target)
            else:
                queue(db, 'generate', target)
            return
    if kind in ('clean', 'clean_generated'):
        mode = CLEAN_MODE if kind == 'clean' else GENERATED_CLEAN_MODE
        if mode == 'off':
            log.info('Cleanup held: %s %s', kind, target)
            update_task(db, rowid, 'held')
            return
        if kind == 'clean':
            try:
                cleanup_safe(target, CLEAN_MODE == 'apply')
            except RuntimeError as exc:
                update_task(db, rowid, 'held')
                log.error('Cleanup held: %s', exc)
                return
        elif GENERATED_CLEAN_MODE == 'apply' and (not all(root.is_dir() for root in ROOTS) or not MEDIA_SENTINEL.is_file()):
            update_task(db, rowid, 'held')
            log.error('Generated cleanup held: media roots/sentinel missing')
            return
    if not APPLY:
        log.info('DRY RUN: would submit %s target=%s', kind, target)
        return
    if kind == 'scan':
        jobid = gql(SCAN, {'input': scan_input(target)})['metadataScan']
    elif kind == 'caption_scan':
        media = subtitle_files.Media(ROOTS, MEDIA_SENTINEL)
        try:
            with media.directory(Path(target)):
                pass
        except FileNotFoundError:
            if media.available():
                update_task(db, rowid, 'finished')
            return
        except OSError:
            return
        with db:  # A change during the submission sets it again.
            db.execute('UPDATE tasks SET dirty=0 WHERE id=?', (rowid,))
        try:
            jobid = gql(SCAN, {'input': {'paths': [target], **CAPTION_SCAN_OPTIONS}})['metadataScan']
        except (RuntimeError, ValueError, requests.RequestException) as exc:
            log.warning('Caption scan submission failed for %s: %s', target, exc)
            retry_task(db, rowid, charged_attempt=attempts + 1)
            return
        if not jobid:
            retry_task(db, rowid, charged_attempt=attempts + 1)
            return
    elif kind == 'generate':
        jobid = gql(GENERATE, {'input': {'sceneIDs': [target], 'phashes': True}})['metadataGenerate']
    elif kind == 'identify':
        jobid = gql(IDENTIFY, {'input': {'sceneIDs': [target], 'sources': settings['sources'], 'options': settings['options']}})['metadataIdentify']
    elif kind == 'clean':
        jobid = gql(CLEAN_METADATA, {'input': {
            'paths': [target], 'ignoreZipFileContents': True,
            'dryRun': CLEAN_MODE != 'apply'
        }})['metadataClean']
    elif kind == 'autotag':
        jobid = gql(AUTO_TAG, {'input': {'paths': [str(r) for r in ROOTS]}})['metadataAutoTag']
    elif kind == 'generate_all':
        jobid = gql(GENERATE, {'input': {
            'covers': True, 'sprites': True, 'previews': True,
            'phashes': True, 'imageThumbnails': True,
            'imagePreviews': True, 'clipPreviews': True,
            'paths': [str(r) for r in ROOTS], 'overwrite': False
        }})['metadataGenerate']
    elif kind == 'clean_generated':
        jobid = gql(CLEAN_GENERATED, {'input': {
            'blobFiles': True, 'sprites': True, 'screenshots': True,
            'transcodes': True, 'markers': True,
            'imageThumbnails': True, 'dryRun': GENERATED_CLEAN_MODE != 'apply'
        }})['metadataCleanGenerated']
    elif kind == 'optimize':
        jobid = gql(OPTIMIZE)['optimiseDatabase']
    elif kind == 'backup':
        back_up_database(db, rowid, attempts)
        return
    else:
        raise RuntimeError(f'Unexpected task kind: {kind}')
    if not jobid:
        recover_task(db, rowid, kind, target, charged_attempt=attempts + 1)
        return
    update_task(db, rowid, 'running', str(jobid), attempts + 1)
    log.info('Submitted %s job %s for %s', kind, jobid, target)


def schedule_rescan(db):
    """Periodic root scans catch changes missed while inotify was offline."""
    now = time.time()
    previous = db.execute("SELECT value FROM settings WHERE key='last_root_rescan'").fetchone()
    if previous and now - float(previous[0]) < FULL_SCAN_INTERVAL:
        return
    # Initial run schedules recovery scan, but it remains dry-run unless APPLY=1.
    for root in ROOTS:
        queue(db, 'scan', str(root))
    db.execute("INSERT INTO settings(key,value) VALUES('last_root_rescan',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(now),))
    db.commit()
    log.info('Scheduled periodic root reconciliation scans')


def wait_for_stash(db):
    """Read the library for the first time. Return False if the sidecar is stopped before Stash answers."""
    while not stop.is_set():
        try:
            reconcile(db)
            return True
        except Exception as error:
            problem = explain(error)
            if problem is None:
                raise
            log.error('%s. Trying again in %d seconds', problem, STARTUP_RETRY)
        stop.wait(STARTUP_RETRY)
    return False


def check_library_paths():
    """Scans do nothing if the sidecar and Stash see the media at different paths."""
    try:
        library = [Path(entry['path'])
                   for entry in gql(LIBRARY_PATHS)['configuration']['general']['stashes']]
    except Exception:
        log.warning('Could not compare the watched directories with the Stash library', exc_info=True)
        return
    for root in ROOTS:
        if not any(root.is_relative_to(path) or path.is_relative_to(root) for path in library):
            log.warning('%s is not in the Stash library, so Stash will not scan it. Stash uses: %s. '
                        'Mount the media at the same path in both containers',
                        root, ', '.join(map(str, library)) or 'no folders')


def main():
    global heartbeat
    healthcheck.clear_heartbeat()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    db = database()
    log.info('Version %s mode=%s library_cleanup=%s generated_cleanup=%s maintenance=%s',
             VERSION, 'APPLY' if APPLY else 'DRY RUN', CLEAN_MODE, GENERATED_CLEAN_MODE,
             'ON' if MAINTENANCE else 'OFF')
    if SUBTITLES_ENABLED:
        log.info('Subtitle discovery enabled (backfill=%s)', 'ON' if SUBTITLE_BACKFILL else 'OFF')
    legacy_cleanup_tasks(db)
    release_lost_tasks(db)
    if not wait_for_stash(db):
        db.close()
        return
    check_library_paths()
    reports = None
    folders = None
    empty_directory_grace = None
    if EMPTY_DIRECTORY_CLEANUP and APPLY:
        try:
            empty_directory_grace = directory_cleanup.configured_grace()
        except ValueError:
            log.exception('Invalid empty-directory cleanup configuration; cleanup disabled')
    if DIRECTORY_REPORTS_ENABLED or empty_directory_grace is not None:
        directory_reports.initialize(db)
        reports = directory_reports.DirectoryReports(
            subtitle_files.Media(ROOTS, MEDIA_SENTINEL), EXTENSIONS, STABLE,
        )
        reports.recheck_leftovers(db)
        folders = folder_review.FolderReview(
            reports, folder_review.delete_roots(LEFTOVER_DELETE_ROOTS, ROOTS), manage=APPLY,
            wait=folder_review.delete_wait(LEFTOVER_DELETE_WAIT),
        )
    moves = subtitle_moves.MoveLog(STABLE) if SUBTITLES_ENABLED and APPLY else None
    observer = Observer()
    for root in ROOTS:
        if not root.is_dir():
            raise RuntimeError(f'Missing watch directory: {root}')
        observer.schedule(Handler(reports, moves), str(root), recursive=True)
        log.info('Watching %s', root)
    observer.start()
    worker = None
    caption_policy = None
    if SUBTITLES_ENABLED and APPLY:
        try:
            config = subtitle_worker.Config.from_env()
        except ValueError:
            log.exception('Invalid subtitle worker configuration; Stash jobs can still proceed')
        else:
            caption_policy = config.caption_policy
            media = subtitle_files.Media(ROOTS, MEDIA_SENTINEL)
            on_caption_removed = reports.note_owned_caption_removal if empty_directory_grace is not None else None
            worker = threading.Thread(target=subtitle_worker.run, args=(DB_PATH, media, config, stop),
                                      kwargs={'stable_seconds': STABLE, 'cleanup_grace': CLEAN_DELAY,
                                              'on_caption_removed': on_caption_removed, 'moves': moves},
                                      name='subtitle-worker', daemon=True)
            worker.start()
    api = status_api.start(
        os.getenv('AUTOMATION_API_PORT', ''), DB_PATH, subtitle_files.Media(ROOTS, MEDIA_SENTINEL),
        dict(version=VERSION, mode='apply' if APPLY else 'dry-run', subtitles_enabled=SUBTITLES_ENABLED,
             manage=worker is not None, caption_policy=caption_policy),
        folders=folders,
    )
    last = 0
    try:
        if worker is not None or not (SUBTITLES_ENABLED and APPLY):
            threads = [observer, *observer.emitters]
            if worker is not None:
                threads.append(worker)
            heartbeat = healthcheck.Heartbeat(threads)
            heartbeat.record()
        while not stop.wait(POLL):
            if heartbeat is not None:
                heartbeat.record()
            stable_events(db)
            stable_directories(db)
            if reports is not None:
                reports.settle(db)
            if time.monotonic() - last >= RECONCILE:
                if empty_directory_grace is not None:
                    try:
                        directory_cleanup.clean_due(
                            db, reports.media, reports.remove_empty, now=time.time(), grace=empty_directory_grace,
                        )
                    except (OSError, sqlite3.Error):
                        log.exception('Empty-directory cleanup failed; other Stash jobs can still proceed')
                try:
                    reconcile(db)
                    schedule_rescan(db)
                    schedule_maintenance(db)
                    queue_new_scenes(db)
                    if SUBTITLES_ENABLED and APPLY:
                        try:
                            queue_caption_scans(db)
                        except sqlite3.Error:
                            log.exception('Could not queue caption scans; other Stash jobs can still proceed')
                    advance(db)
                except Exception as error:
                    problem = explain(error)
                    if problem:
                        log.error('%s. Trying again in %d seconds', problem, RECONCILE)
                    else:
                        log.exception('Reconciliation/processing failed; will retry')
                last = time.monotonic()
    finally:
        heartbeat = None
        healthcheck.clear_heartbeat()
        stop.set()
        status_api.stop(api)
        observer.stop()
        observer.join()
        if worker is not None:
            worker.join(timeout=2)
        db.close()
        log.info('Stopped')


if __name__ == '__main__':
    main()
