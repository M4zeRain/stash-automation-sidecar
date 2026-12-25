from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import automation
import healthcheck


class HealthcheckTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / 'heartbeat'
        self.clock = self.enterContext(patch.object(healthcheck, 'time'))
        self.clock.monotonic.return_value = 100

    def test_heartbeat_expires_when_progress_stops(self):
        heartbeat = healthcheck.Heartbeat([Mock()], self.path)
        self.assertIn('missing', healthcheck.health_error(self.path))
        heartbeat.record()
        self.assertIsNone(healthcheck.health_error(self.path))
        self.clock.monotonic.return_value += healthcheck.MAX_HEARTBEAT_AGE
        self.assertIn('stale', healthcheck.health_error(self.path))
        heartbeat.record()
        self.assertIsNone(healthcheck.health_error(self.path))

    def test_stopped_thread_invalidates_fresh_heartbeat(self):
        observer, worker = Mock(), Mock()
        heartbeat = healthcheck.Heartbeat([observer, worker], self.path)
        heartbeat.record()
        worker.is_alive.return_value = False
        heartbeat.record()
        self.assertIn('missing', healthcheck.health_error(self.path))

    def test_main_publishes_after_startup_and_clears_on_shutdown(self):
        heartbeat_type = healthcheck.Heartbeat
        clear = healthcheck.clear_heartbeat
        observer = Mock(emitters=[Mock()])
        stop = Mock()
        stop.wait.side_effect = [False, True]
        stop.is_set.return_value = False
        self.path.write_text('100')  # Simulate a fresh marker left after a restart.

        def verify_startup(db):
            self.assertTrue(observer.start.called)
            self.assertIsNone(healthcheck.health_error(self.path))

        self.enterContext(patch.multiple(
            automation, ROOTS=(self.root,), SUBTITLES_ENABLED=False, stop=stop,
            database=Mock(), legacy_cleanup_tasks=Mock(), release_lost_tasks=Mock(), Observer=Mock(return_value=observer),
            reconcile=Mock(side_effect=lambda db: self.assertFalse(self.path.exists())),
            stable_events=Mock(side_effect=verify_startup), stable_directories=Mock(),
        ))
        self.enterContext(patch.object(automation.signal, 'signal'))
        self.enterContext(patch.object(automation, 'time', Mock(monotonic=Mock(return_value=0))))
        self.enterContext(patch.object(healthcheck, 'clear_heartbeat', side_effect=lambda: clear(self.path)))
        self.enterContext(patch.object(healthcheck, 'Heartbeat', side_effect=lambda threads: heartbeat_type(threads, self.path)))
        automation.main()
        self.assertIn('missing', healthcheck.health_error(self.path))
        observer.stop.assert_called_once()
