"""Drain and resume the subtitle queue without restarting the sidecar."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import time

import subtitle_queue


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


def main(argv=None, *, db_path=Path('/config/state.db')):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('status')
    actions.add_parser('pause').add_argument('scope', choices=('backfill', 'all'))
    actions.add_parser('resume')
    args = parser.parse_args(argv)
    mode = 'ro' if args.action == 'status' else 'rw'
    try:
        with closing(sqlite3.connect(f'{db_path.resolve().as_uri()}?mode={mode}', uri=True, timeout=5)) as db:
            if args.action == 'pause':
                subtitle_queue.set_pause(db, args.scope)
            elif args.action == 'resume':
                subtitle_queue.set_pause(db, 'none')
            report(db, time.time())
    except sqlite3.Error as exc:
        raise SystemExit(f'Subtitle maintenance could not read or update the queue. {exc}') from exc


if __name__ == '__main__':
    main()
