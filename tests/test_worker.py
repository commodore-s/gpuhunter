"""The desktop app's background checker: scheduling, pausing, failures."""
import queue
import time
import unittest
from unittest import mock

import monitor
import storage
import worker

SETTINGS = {'check_interval_minutes': 15}


def drain(events):
    out = []
    while not events.empty():
        out.append(events.get_nowait()[0])
    return out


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

    def wait_for(self, cond, timeout=5):
        end = time.time() + timeout
        while time.time() < end and not cond():
            time.sleep(0.05)
        return cond()

    def test_auto_start_runs_once_then_waits_the_interval(self):
        self.w.start(auto_start=True)
        self.assertTrue(self.wait_for(lambda: self.runs and not self.w.running))
        time.sleep(1.5)
        self.assertEqual(len(self.runs), 1)
        minutes = (self.w.next_run_at - time.time()) / 60
        self.assertTrue(15 * 0.85 - 0.1 <= minutes <= 15 * 1.15, minutes)
        self.assertEqual(drain(self.events), ['pass_started', 'pass_done'])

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
        kinds = drain(self.events)
        self.assertIn('error', kinds)
        self.assertFalse(self.w.running)


if __name__ == '__main__':
    unittest.main()
