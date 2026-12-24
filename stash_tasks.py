"""The queue of Stash tasks, shared by the main loop and subtitle changes."""

import time


def queue(db, kind, target, *, commit=True):
    """Coalesce work; re-arm completed tasks, never overwrite an active job."""
    now = time.time()
    row = db.execute('SELECT id,status FROM tasks WHERE kind=? AND target=?', (kind, target)).fetchone()
    if row is None:
        db.execute('INSERT INTO tasks(kind,target,status,updated_at) VALUES(?,?,?,?)', (kind, target, 'pending', now))
    elif row[1] in ('finished', 'failed', 'cancelled', 'held'):
        db.execute("UPDATE tasks SET status='pending',job_id=NULL,updated_at=?,attempts=0,dirty=0 WHERE id=?", (now, row[0]))
    elif row[1] == 'pending' and kind != 'caption_scan':
        db.execute('UPDATE tasks SET updated_at=? WHERE id=?', (now, row[0]))
    elif kind == 'caption_scan' or (row[1] in ('running', 'unknown') and kind == 'scan'):
        # A file changed after the scan was submitted: don't lose the follow-up scan. A pending caption
        # scan can be on its way to Stash already, because the worker thread queues them too.
        db.execute('UPDATE tasks SET dirty=1 WHERE id=?', (row[0],))
    # An active job is never submitted twice.
    if commit:
        db.commit()
