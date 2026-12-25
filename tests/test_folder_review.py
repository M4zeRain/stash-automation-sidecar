from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from watchdog.events import FileCreatedEvent, FileDeletedEvent, FileModifiedEvent

import automation
import directory_reports
import folder_review
from subtitle_files import Media


class FolderFixture(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.temp / 'external'
        self.torrents = self.temp / 'torrents'
        self.root.mkdir()
        self.torrents.mkdir()
        self.sentinel = self.temp / 'volume-ok'
        self.sentinel.touch()
        self.db = self.enterContext(closing(sqlite3.connect(self.temp / 'state.db')))
        directory_reports.initialize(self.db)
        self.reports = directory_reports.DirectoryReports(
            Media((self.root, self.torrents), self.sentinel), automation.EXTENSIONS, 120,
        )
        self.enterContext(patch.object(automation, 'ROOTS', (self.root, self.torrents)))
        self.watcher = automation.Handler(self.reports)
        self.review = folder_review.FolderReview(self.reports, (self.root,), manage=True)
        self.later = time.time() + folder_review.DEFAULT_WAIT + 60
        self.folder = self.leftovers('download')

    def leftovers(self, name, files=('info.nfo', 'notes.txt'), root=None):
        folder = (root or self.root) / name
        folder.mkdir()
        for file in files:
            (folder / file).write_text(file)
        self.watcher.dispatch(FileDeletedEvent(str(folder / 'video.mp4')))
        self.settle()
        return folder

    def settle(self):
        with patch.object(directory_reports.time, 'monotonic', return_value=10**12):
            self.reports.settle(self.db)

    def page(self, view='review', **options):
        return self.review.page(self.db, view, **{'limit': 50, 'offset': 0, 'now': self.later, **options})

    def only(self, view='review', **options):
        record, = self.page(view, **options)['folders']
        return record

    def act(self, action, folder=None, *, fingerprint=None, now=None, **options):
        folder = folder or self.folder
        if fingerprint is None:
            fingerprint = next(record['fingerprint'] for record in self.page()['folders'] if record['path'] == str(folder))
        return self.review.act(self.db, str(folder), fingerprint, action, now=now or self.later, **options)

    def refused(self, code, *args, **options):
        with self.assertRaises(folder_review.Refused) as caught:
            self.act(*args, **options)
        self.assertEqual(caught.exception.code, code)


class FolderReviewTests(FolderFixture):
    def test_folders_are_listed_with_their_files(self):
        other = self.leftovers('another', ('cover.txt',), self.torrents)
        page = self.page()
        self.assertEqual((page['total'], page['counts']), (2, {'review': 2, 'kept': 0}))
        first, second = page['folders']
        self.assertEqual((first['path'], first['file_count'], first['size'], first['files']),
                         (str(self.folder), 2, 17, [{'name': 'info.nfo', 'size': 8}, {'name': 'notes.txt', 'size': 9}]))
        self.assertEqual((first['delete'], first['reason']), (True, None))
        self.assertEqual((second['path'], second['delete'], second['reason']), (str(other), False, 'location_not_allowed'))
        self.assertEqual([record['path'] for record in self.page(limit=1, offset=1)['folders']], [str(other)])

    def test_reading_the_list_changes_nothing(self):
        before = list(self.db.iterdump())
        with closing(sqlite3.connect(f'file:{self.temp / "state.db"}?mode=ro', uri=True)) as db:
            self.review.page(db, 'review', limit=50, offset=0, now=self.later)
        self.assertEqual(list(self.db.iterdump()), before)
        self.assertEqual(len(list(self.folder.iterdir())), 2)

    def test_a_folder_that_no_longer_qualifies_is_left_out(self):
        for change in (lambda: (self.folder / 'new.mp4').touch(), lambda: (self.folder / 'nested').mkdir(),
                       lambda: (self.folder / 'link').symlink_to(self.folder / 'notes.txt')):
            change()
            with self.subTest(files=os.listdir(self.folder)):
                self.assertEqual(self.page()['folders'], [])
                self.refused('folder_changed', 'delete', fingerprint='0' * 64)
            for name in ('new.mp4', 'link'):
                (self.folder / name).unlink(missing_ok=True)
            if (self.folder / 'nested').exists():
                (self.folder / 'nested').rmdir()
        self.assertEqual(len(self.page()['folders']), 1)

    def test_delete_removes_the_shown_files_and_the_folder(self):
        self.assertEqual(self.act('delete'), {'removed': 2, 'total': 2, 'folder_removed': True, 'stopped': None})
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.page()['counts'], {'review': 0, 'kept': 0})
        record, = folder_review.history(self.db)
        self.assertEqual((record['path'], record['files'], record['removed'], record['folder_removed']),
                         (str(self.folder), ['info.nfo', 'notes.txt'], 2, True))
        self.assertTrue(self.reports.own_removal(str(self.folder)))
        self.refused('not_listed', 'delete', fingerprint='0' * 64)

    def test_delete_is_refused(self):
        torrent = self.leftovers('torrent', root=self.torrents)
        many = self.leftovers('many', [f'{number}.txt' for number in range(folder_review.MAX_FILES + 1)])
        self.refused('location_not_allowed', 'delete', torrent)
        self.refused('too_many_files', 'delete', many)
        self.refused('changed_recently', 'delete', now=time.time())
        self.refused('folder_changed', 'delete', fingerprint='0' * 64)
        shown = self.only_for(self.folder)
        for unlisted in (self.root, self.root / 'elsewhere', self.folder / '..' / 'download'):
            with self.subTest(path=unlisted):
                self.refused('not_listed', 'delete', unlisted, fingerprint=shown['fingerprint'])
        self.review.manage = False
        self.refused('changes_off', 'delete')
        self.assertEqual(self.only_for(self.folder)['delete'], False)
        self.review.manage = True
        self.sentinel.unlink()
        self.refused('storage_unavailable', 'delete', fingerprint=shown['fingerprint'])
        for folder, count in ((self.folder, 2), (torrent, 2), (many, folder_review.MAX_FILES + 1)):
            self.assertEqual(len(list(folder.iterdir())), count)
        self.assertEqual(list(folder_review.history(self.db)), [])

    def test_the_wait_can_be_changed(self):
        now = time.time() + 60
        self.assertEqual(self.only(now=now)['reason'], 'changed_recently')
        self.review.wait = 120
        record = self.only(now=now)
        self.assertEqual((record['reason'], record['delete_after']), ('changed_recently', record['changed_at'] + 120))
        self.review.wait = 30
        self.assertEqual((self.only(now=now)['delete'], self.only(now=now)['reason']), (True, None))
        self.assertEqual(self.act('delete', now=now)['removed'], 2)

    def test_without_a_wait_a_folder_can_be_deleted_at_once(self):
        self.review.wait = 0
        # A clock that was set back must not bring the wait back.
        self.assertEqual(self.act('delete', now=time.time() - 60)['removed'], 2)

    def test_the_wait_can_be_skipped_but_not_the_other_checks(self):
        now = time.time()
        torrent = self.leftovers('torrent', root=self.torrents)
        many = self.leftovers('many', [f'{number}.txt' for number in range(folder_review.MAX_FILES + 1)])
        self.refused('changed_recently', 'delete', now=now)
        self.refused('location_not_allowed', 'delete', torrent, now=now, skip_wait=True)
        self.refused('too_many_files', 'delete', many, now=now, skip_wait=True)
        self.refused('folder_changed', 'delete', now=now, skip_wait=True, fingerprint='0' * 64)
        self.assertEqual(self.act('delete', now=now, skip_wait=True)['removed'], 2)
        self.assertFalse(self.folder.exists())

    def test_the_configured_wait(self):
        for text, expected in (('', 3600), ('0', 0), ('900', 900), ('1.5', 1.5)):
            with self.subTest(text=text):
                self.assertEqual(folder_review.delete_wait(text), expected)
        for text in ('-1', 'nan', 'inf', 'soon'):
            with self.subTest(text=text), self.assertLogs('stash-automation.folders', 'ERROR'):
                self.assertEqual(folder_review.delete_wait(text), 3600)

    def only_for(self, folder):
        return next(record for record in self.page()['folders'] if record['path'] == str(folder))

    def test_a_change_after_the_list_was_shown_prevents_the_deletion(self):
        shown = self.only()['fingerprint']
        notes = self.folder / 'notes.txt'
        for change in (lambda: (self.folder / 'added.txt').touch(), lambda: notes.write_text('something else'),
                       lambda: notes.rename(self.folder / 'renamed.txt')):
            change()
            self.refused('folder_changed', 'delete', fingerprint=shown)
        self.assertEqual(len(list(self.folder.iterdir())), 3)

    def test_a_folder_replaced_by_a_symlink_is_left_alone(self):
        shown = self.only()['fingerprint']
        moved = self.temp / 'moved'
        self.folder.rename(moved)
        self.folder.symlink_to(moved)
        self.refused('folder_changed', 'delete', fingerprint=shown)
        self.assertEqual(len(list(moved.iterdir())), 2)

    def test_deletion_stops_at_a_file_that_changes_meanwhile(self):
        unlink = os.unlink

        def interfere(name, **options):
            unlink(name, **options)
            (self.folder / 'notes.txt').write_text('written just now')

        with patch.object(folder_review.os, 'unlink', side_effect=interfere):
            self.assertEqual(self.act('delete'), {'removed': 1, 'total': 2, 'folder_removed': False, 'stopped': 'changed'})
        self.assertEqual((self.folder / 'notes.txt').read_text(), 'written just now')
        self.assertEqual(next(folder_review.history(self.db))['removed'], 1)
        self.assertEqual([file['name'] for file in self.only()['files']], ['notes.txt'])

    def test_a_file_added_during_the_deletion_keeps_the_folder(self):
        unlink = os.unlink

        def interfere(name, **options):
            unlink(name, **options)
            (self.folder / 'added.txt').write_text('new')

        with patch.object(folder_review.os, 'unlink', side_effect=interfere):
            self.assertEqual(self.act('delete'), {'removed': 2, 'total': 2, 'folder_removed': False, 'stopped': None})
        self.assertEqual(os.listdir(self.folder), ['added.txt'])

    def test_deletion_stops_at_an_error(self):
        with patch.object(folder_review.os, 'unlink', side_effect=PermissionError('fixture')):
            with self.assertLogs('stash-automation.folders', 'WARNING'):
                self.assertEqual(self.act('delete'),
                                 {'removed': 0, 'total': 2, 'folder_removed': False, 'stopped': 'failed'})
        self.assertEqual(self.page()['total'], 1)

    def test_nothing_is_deleted_if_it_cannot_be_recorded(self):
        fingerprint = self.only()['fingerprint']
        self.db.execute('PRAGMA query_only=1')
        with self.assertRaises(sqlite3.Error):
            self.act('delete', fingerprint=fingerprint)
        self.assertEqual(len(list(self.folder.iterdir())), 2)

    def test_the_result_is_reported_even_if_it_cannot_be_recorded(self):
        unlink = os.unlink

        def interfere(name, **options):
            unlink(name, **options)
            self.db.execute('PRAGMA query_only=1')

        with patch.object(folder_review.os, 'unlink', side_effect=interfere):
            with self.assertLogs('stash-automation.folders', 'ERROR'):
                self.assertEqual(self.act('delete')['removed'], 2)
        self.assertIsNone(next(folder_review.history(self.db))['removed'])

    def test_linked_copies_of_one_file_are_all_deleted(self):
        os.link(self.folder / 'notes.txt', self.folder / 'zcopy.txt')
        self.assertEqual(self.act('delete')['removed'], 3)
        self.assertFalse(self.folder.exists())

    def test_a_kept_folder_is_hidden_until_it_is_shown_again(self):
        self.act('keep')
        self.assertEqual((self.page()['folders'], self.page()['counts']), ([], {'review': 0, 'kept': 1}))
        kept = self.only('kept')
        self.assertEqual((kept['path'], kept['delete']), (str(self.folder), False))
        self.refused('not_listed', 'delete', fingerprint=kept['fingerprint'])
        self.watcher.dispatch(FileCreatedEvent(str(self.folder / 'notes.txt')))
        self.settle()
        self.assertEqual(self.page()['counts'], {'review': 0, 'kept': 1})
        self.act('show', fingerprint=kept['fingerprint'])
        self.assertEqual(self.page()['counts'], {'review': 1, 'kept': 0})

    def test_a_kept_folder_returns_when_its_files_change(self):
        for event, change in ((FileCreatedEvent, lambda path: path.touch()),
                              (FileModifiedEvent, lambda path: path.write_text('more'))):
            self.act('keep')
            path = self.folder / 'added.txt'
            change(path)
            self.watcher.dispatch(event(str(path)))
            self.settle()
            self.assertEqual(self.page()['counts'], {'review': 1, 'kept': 0})

    def test_changes_made_while_stopped_are_found_at_startup(self):
        gone = self.leftovers('gone')
        self.act('keep')
        (self.folder / 'added.txt').touch()
        for path in gone.iterdir():
            path.unlink()
        gone.rmdir()
        self.reports.recheck_leftovers(self.db)
        self.settle()
        self.assertEqual(self.page()['counts'], {'review': 1, 'kept': 0})

    def test_folders_on_an_unmounted_disk_are_remembered_at_startup(self):
        self.act('keep')
        away = self.temp / 'away'
        self.root.rename(away)
        self.root.mkdir()  # The empty mount point.
        self.reports.recheck_leftovers(self.db)
        self.settle()
        self.root.rmdir()
        away.rename(self.root)
        self.assertEqual(self.page()['counts'], {'review': 0, 'kept': 1})

    def test_a_folder_that_became_a_symlink_loop_does_not_stop_the_watcher(self):
        for path in self.folder.iterdir():
            path.unlink()
        self.folder.rmdir()
        self.folder.symlink_to(self.folder)
        # Python 3.12 raises this for a loop, and 3.13 raises an OSError.
        with patch.object(Path, 'resolve', side_effect=RuntimeError('Symlink loop')):
            self.reports.recheck_leftovers(self.db)
            self.settle()
            self.assertEqual(self.page()['folders'], [])

    def test_a_removed_folder_is_forgotten(self):
        self.act('keep')
        for path in self.folder.iterdir():
            path.unlink()
        self.folder.rmdir()
        self.watcher.dispatch(FileDeletedEvent(str(self.folder / 'notes.txt')))
        self.settle()
        self.assertEqual(self.page()['counts'], {'review': 0, 'kept': 0})
        self.assertEqual(self.db.execute('SELECT count(*) FROM folder_review_kept').fetchone(), (0,))

    def test_an_unreadable_folder_is_shown_without_files(self):
        with patch.object(folder_review, 'read', side_effect=PermissionError('fixture')):
            record = self.only()
        self.assertEqual((record['files'], record['delete'], record['reason'], record['fingerprint']),
                         ([], False, 'unreadable', None))

    def test_unavailable_storage_is_reported(self):
        self.sentinel.unlink()
        with self.assertRaises(folder_review.Refused) as caught:
            self.page()
        self.assertEqual(caught.exception.code, 'storage_unavailable')

    def test_delete_locations_must_be_watched(self):
        roots = (Path('/media/external'), Path('/media/torrents'))
        self.assertEqual(folder_review.delete_roots('', roots), ())
        self.assertEqual(folder_review.delete_roots('/media/external/', roots), roots[:1])
        with self.assertLogs('stash-automation.folders', 'ERROR') as logs:
            self.assertEqual(folder_review.delete_roots('/media:/media/torrents:/media/external/sub', roots), roots[1:])
        self.assertEqual(len(logs.output), 2)

    def test_the_innermost_watched_directory_decides(self):
        inner = self.root / 'inner'
        inner.mkdir()
        self.reports.media.roots = (self.root, inner)
        self.refused('location_not_allowed', 'delete', self.leftovers('nested', root=inner))

    def test_a_folder_on_another_volume_is_not_deleted(self):
        with self.reports.media.directory(self.folder) as fd:
            folder = folder_review.read(fd, self.reports.extensions)
        self.assertIsNone(self.review.refusal(self.folder, folder, self.later))
        elsewhere = folder._replace(device=folder.device + 1)
        self.assertEqual(self.review.refusal(self.folder, elsewhere, self.later), 'location_not_allowed')

    def test_a_folder_name_that_is_not_valid_text_does_not_stop_the_watcher(self):
        folder = Path(os.fsdecode(os.fsencode(self.root) + b'/bad-\xff'))
        folder.mkdir()
        (folder / 'notes.txt').touch()
        self.watcher.dispatch(FileDeletedEvent(str(folder / 'video.mp4')))
        self.settle()
        self.assertEqual(self.page()['total'], 1)
        self.assertEqual(self.reports.pending, {})

    def test_a_file_name_that_is_not_valid_text_can_be_deleted(self):
        Path(os.fsdecode(os.fsencode(self.folder) + b'/bad-\xff.txt')).touch()
        self.assertEqual(self.act('delete')['removed'], 3)


class FolderCommandTests(FolderFixture):
    """The same choices from the command line, for a sidecar without the plugin."""

    def setUp(self):
        super().setUp()
        for name, value in (('MEDIA_SENTINEL', self.sentinel), ('LEFTOVER_DELETE_ROOTS', str(self.root)), ('APPLY', True)):
            self.enterContext(patch.object(automation, name, value))

    def run_command(self, *args, now=None):
        output = io.StringIO()
        with patch.object(directory_reports.time, 'time', return_value=now or self.later), redirect_stdout(output):
            directory_reports.main([str(arg) for arg in args], db_path=self.temp / 'state.db')
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def stopped(self, text, *args, **options):
        with self.assertRaises(SystemExit) as caught:
            self.run_command(*args, **options)
        self.assertIn(text, str(caught.exception))

    def test_list_shows_the_same_folders_as_the_plugin(self):
        self.leftovers('another', ('cover.txt',), self.torrents)
        self.assertEqual(self.run_command('--leftovers'), self.page()['folders'])
        self.assertEqual(self.run_command('--kept'), [])

    def test_the_list_is_not_cut_off(self):
        for number in range(60):
            self.leftovers(f'more-{number}', ('a.txt',))
        self.assertEqual(len(self.run_command('--leftovers')), 61)

    def test_an_empty_list_says_so_without_changing_the_output(self):
        for args, message in ((['--kept'], 'No kept folders.'), (['--leftovers'], 'No folders with leftover files.')):
            errors = io.StringIO()
            with redirect_stderr(errors):
                self.assertEqual(self.run_command(*args), [])
            self.assertEqual(errors.getvalue().strip(), message)
            if args == ['--kept']:
                self.run_command('--keep', self.folder)

    def test_delete_previews_until_it_is_confirmed(self):
        before = list(self.db.iterdump())
        shown, = self.run_command('--delete', self.folder)
        self.assertEqual(shown, self.only())
        self.assertEqual(list(self.db.iterdump()), before)
        self.assertEqual(len(list(self.folder.iterdir())), 2)
        self.assertEqual(self.run_command('--delete', f'{self.folder}/', '--confirm', shown['fingerprint']),
                         [{'path': str(self.folder), 'removed': 2, 'total': 2, 'folder_removed': True, 'stopped': None}])
        self.assertFalse(self.folder.exists())
        self.assertEqual(next(folder_review.history(self.db))['removed'], 2)

    def test_delete_refuses_files_that_changed_after_the_preview(self):
        shown, = self.run_command('--delete', self.folder)
        (self.folder / 'added.txt').touch()
        self.stopped('files changed', '--delete', self.folder, '--confirm', shown['fingerprint'])
        self.assertEqual(len(list(self.folder.iterdir())), 3)

    def test_delete_keeps_the_limits_of_the_plugin(self):
        torrent = self.leftovers('torrent', root=self.torrents)
        shown, = self.run_command('--delete', torrent)
        self.stopped('AUTOMATION_LEFTOVER_DELETE_ROOTS', '--delete', torrent, '--confirm', shown['fingerprint'])
        shown, = self.run_command('--delete', self.folder)
        self.stopped('recently', '--delete', self.folder, '--confirm', shown['fingerprint'], now=time.time())
        with patch.object(automation, 'APPLY', False):
            self.stopped('dry-run', '--delete', self.folder, '--confirm', shown['fingerprint'])
        self.assertEqual([len(list(folder.iterdir())) for folder in (torrent, self.folder)], [2, 2])

    def test_delete_now_skips_the_wait(self):
        now = time.time()
        shown, = self.run_command('--delete', self.folder, now=now)
        self.assertEqual(shown['reason'], 'changed_recently')
        self.stopped('--now', '--delete', self.folder, '--confirm', shown['fingerprint'], now=now)
        result, = self.run_command('--delete', self.folder, '--confirm', shown['fingerprint'], '--now', now=now)
        self.assertEqual((result['removed'], self.folder.exists()), (2, False))

    def test_now_alone_still_only_previews(self):
        self.run_command('--delete', self.folder, '--now')
        self.assertEqual(len(list(self.folder.iterdir())), 2)

    def test_commands_use_the_configured_wait(self):
        with patch.object(automation, 'LEFTOVER_DELETE_WAIT', '0'):
            self.assertTrue(self.run_command('--leftovers', now=time.time())[0]['delete'])

    def test_a_deletion_that_stopped_early_is_an_error(self):
        shown, = self.run_command('--delete', self.folder)
        with patch.object(folder_review.os, 'unlink', side_effect=PermissionError('fixture')):
            with self.assertLogs('stash-automation.folders', 'WARNING'):
                self.stopped('0 of 2', '--delete', self.folder, '--confirm', shown['fingerprint'])

    def test_keep_and_show_again(self):
        self.assertEqual(self.run_command('--keep', self.folder), [{'path': str(self.folder), 'kept': True}])
        self.assertEqual(self.run_command('--leftovers'), [])
        self.assertEqual([record['path'] for record in self.run_command('--kept')], [str(self.folder)])
        self.stopped('not in this list', '--delete', self.folder)
        self.stopped('not in this list', '--keep', self.folder)
        self.assertEqual(self.run_command('--show-again', self.folder), [{'path': str(self.folder), 'kept': False}])
        self.assertEqual(len(self.run_command('--leftovers')), 1)
        self.stopped('not in this list', '--show-again', self.folder)

    def test_an_unlisted_folder_is_refused(self):
        other = self.root / 'other'
        other.mkdir()
        (other / 'notes.txt').touch()
        self.stopped('not in this list', '--delete', other)
        self.stopped('not in this list', '--delete', other, '--confirm', '0' * 64)

    def test_unavailable_storage_stops_the_command(self):
        self.sentinel.unlink()
        self.stopped('storage', '--leftovers')

    def test_confirm_needs_delete(self):
        with patch('sys.stderr', io.StringIO()):
            self.stopped('2', '--keep', self.folder, '--confirm', '0' * 64)
            self.stopped('2', '--keep', self.folder, '--now')


if __name__ == '__main__':
    unittest.main()
