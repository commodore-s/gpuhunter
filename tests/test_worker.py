"""The background checker the desktop app and the daemon share: scheduling,
pausing, failures, and telling watchers what it is doing."""
import queue
import time
import unittest
from unittest import mock

import monitor
import storage
import worker

SETTINGS = {'check_interval_minutes': 15}


class WorkerSchedule(unittest.TestCase):
    def setUp(self):
        self.runs = []
        for p in (mock.patch.object(storage, 'load_config', lambda: {'settings': SETTINGS}),
                  mock.patch.object(storage, 'load_state', lambda: {}),
                  mock.patch.object(monitor, 'run_once', self.fake_run)):
            p.start()
        self.addCleanup(mock.patch.stopall)
        self.events = queue.Queue()
        self.w = worker.Worker(self.events)
        self.addCleanup(self.w.shutdown)

    def fake_run(self, *a, **k):
        self.runs.append(time.time())
        return {'listings': [], 'alerts': [], 'stopped': False}

    def kinds(self):
        """The kinds of event waiting on the queue, without taking any."""
        return [kind for kind, _ in list(self.events.queue)]

    def wait_for(self, cond, timeout=5):
        end = time.time() + timeout
        while time.time() < end and not cond():
            time.sleep(0.05)
        return cond()

    def test_auto_start_runs_once_then_waits_the_interval(self):
        self.w.start(auto_start=True)
        self.assertTrue(self.wait_for(lambda: self.kinds()[-1:] == ['status']))  # one check, then scheduled
        time.sleep(1.5)
        self.assertEqual(len(self.runs), 1)
        minutes = (self.w.next_run_at - time.time()) / 60
        self.assertTrue(15 * 0.85 - 0.1 <= minutes <= 15 * 1.15, minutes)
        self.assertEqual(self.kinds(), ['pass_started', 'pass_done', 'status'])

    def test_status_tells_watchers_what_is_happening(self):
        self.w.start(auto_start=False)
        self.assertEqual(self.w.status(), {'running': False, 'paused': True,
                                           'next_run_at': None, 'interval_minutes': 0})
        self.w.check_now()
        self.assertTrue(self.wait_for(lambda: self.kinds()[-1:] == ['status']))
        status = self.w.events.queue[-1][1]
        self.assertEqual((status['running'], status['paused'], status['interval_minutes']),
                         (False, True, 15))
        self.assertGreater(status['next_run_at'], time.time() + 15 * 0.85 * 60 - 60)
        self.w.set_paused(False)
        self.assertEqual((self.w.events.queue[-1][0], self.w.events.queue[-1][1]['paused']), ('status', False))

    def test_arm_settles_the_schedule_before_the_thread_runs(self):
        # The daemon does this before opening its socket, so no client can be told
        # a status that is about to change.
        self.w.arm(auto_start=True)
        self.assertEqual((self.w.paused, self.w.next_run_at is not None), (False, True))
        self.assertFalse(self.w.thread.is_alive())
        self.w.arm(auto_start=False)
        self.assertEqual(self.w.status(), {'running': False, 'paused': True,
                                           'next_run_at': None, 'interval_minutes': 0})
        self.w.arm(auto_start=True, settings={'check_interval_minutes': 45})
        self.assertEqual(self.w.status()['interval_minutes'], 45)  # known before the first check

    def test_paused_start_does_nothing_until_asked(self):
        self.w.start(auto_start=False)
        time.sleep(1.5)
        self.assertEqual(self.runs, [])
        self.w.check_now()
        self.assertTrue(self.wait_for(lambda: len(self.runs) == 1))

    def test_resume_schedules_a_check(self):
        self.w.start(auto_start=False)
        self.w.set_paused(False)
        self.assertTrue(self.wait_for(lambda: len(self.runs) == 1, timeout=6))

    def test_failed_pass_reports_and_keeps_schedule(self):
        def boom(*a, **k):
            raise RuntimeError('store exploded')
        with mock.patch.object(monitor, 'run_once', boom), mock.patch.object(worker.LogFile, 'write'):
            self.w.start(auto_start=True)
            self.assertTrue(self.wait_for(lambda: self.w.next_run_at and self.w.next_run_at > time.time() + 60))
        kinds = self.kinds()
        self.assertIn('error', kinds)
        self.assertFalse(self.w.running)


if __name__ == '__main__':
    unittest.main()
