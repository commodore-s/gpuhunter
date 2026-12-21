"""The background checker the desktop app runs, and its log file.

No UI code here: the worker reports to the window only through a queue of
(kind, data) events, which the window polls - Tk is not thread-safe.
"""
import random
import threading
import time
import traceback

import monitor
import storage


class LogFile:
    """Everything the Log tab shows, also kept in <data folder>\\gpuhunter.log, so
    problems can be diagnosed after the fact (the windowed exe has no console).
    Trimmed to the newer half once it passes 1 MB."""
    path = None
    lock = threading.Lock()
    MAX_BYTES = 1_000_000

    @classmethod
    def open(cls, path):
        cls.path = path
        try:
            if path.exists() and path.stat().st_size > cls.MAX_BYTES:
                data = path.read_bytes()[-cls.MAX_BYTES // 2:]
                path.write_bytes(data[data.find(b'\n') + 1:])
        except OSError:
            pass

    @classmethod
    def write(cls, message):
        if not cls.path:
            return
        stamp = time.strftime('%Y-%m-%d %H:%M:%S')
        try:
            with cls.lock, open(cls.path, 'a', encoding='utf-8') as f:
                f.write(f'{stamp}  {message.rstrip()}\n')
        except OSError:
            pass


class Worker:
    """Runs checks on a background thread: on schedule, or when asked.

    Events put on the queue: ('pass_started', None), ('pass_done', summary),
    ('alert', (listing, kind, reason)), ('notice', text), ('error', text),
    and ('status', dict) whenever what the worker is doing changes - its
    running/paused state, when the next check is due, the interval in use.
    """

    def __init__(self, events):
        self.events = events
        self._wake = threading.Event()
        self._quit = threading.Event()
        self._abort = False
        self._force = False
        self.paused = False
        self.running = False
        self.next_run_at = None
        self.interval_minutes = 0
        self.thread = threading.Thread(target=self._loop, name='checker', daemon=True)

    def status(self):
        """For whoever is watching: what the worker is doing and when it is next due."""
        return {'running': self.running, 'paused': self.paused,
                'next_run_at': self.next_run_at, 'interval_minutes': self.interval_minutes}

    def start(self, auto_start):
        self.arm(auto_start)
        self.thread.start()

    def arm(self, auto_start, settings=None):
        """Settle the schedule before the thread runs (start() does this first):
        paused, or a first check two seconds away; with `settings`, also the
        interval in use. On its own so a daemon can have its worker's status
        settled before the first client connects."""
        self.paused = not auto_start
        self.next_run_at = time.time() + 2 if auto_start else None
        if settings is not None:
            self.interval_minutes = monitor.interval_minutes(settings)

    def check_now(self):
        self._force = True
        self._wake.set()

    def set_paused(self, paused):
        self.paused = paused
        if not paused and self.next_run_at is None:
            self.next_run_at = time.time() + 2
        self._wake.set()
        self._report()

    def stop_current(self):
        self._abort = True

    def reschedule(self, settings):
        """Apply a new interval right away instead of after the current wait."""
        if not self.running:
            self._schedule(settings)

    def shutdown(self):
        self._quit.set()
        self._abort = True
        self._wake.set()

    def _schedule(self, settings):
        minutes = monitor.interval_minutes(settings)
        self.interval_minutes = minutes
        # Jitter so requests don't land at the exact same second every cycle.
        self.next_run_at = time.time() + minutes * 60 * random.uniform(0.85, 1.15) if minutes > 0 else None
        self._report()

    def _report(self):
        self.events.put(('status', self.status()))

    def _loop(self):
        while not self._quit.is_set():
            due = (not self.paused and self.next_run_at is not None and time.time() >= self.next_run_at)
            if self._force or due:
                forced, self._force = self._force, False
                self._run_pass(force=forced)
            self._wake.wait(timeout=1.0)
            self._wake.clear()

    def _run_pass(self, force=False):
        """force: "Check now" - every store, ignoring per-store intervals."""
        self.running = True
        self._abort = False
        self.events.put(('pass_started', None))
        settings = {'check_interval_minutes': 30}  # fallback schedule if the config can't be read
        try:
            config = storage.load_config()
            settings = config['settings']
            state = storage.load_state()
            notifier = monitor.make_notifier(
                settings,
                on_alert=lambda l, k, r: self.events.put(('alert', (l, k, r))),
                on_notice=lambda m: self.events.put(('notice', m)))
            summary = monitor.run_once(config, state, notifier,
                                       should_stop=lambda: self._abort or self._quit.is_set(),
                                       latest_watchlist=lambda: storage.load_config()['watchlist'],
                                       force=force)
            self.events.put(('pass_done', {'state': state, 'count': len(summary['listings']),
                                           'alerts': len(summary['alerts']),
                                           'stopped': summary['stopped']}))
        except Exception as e:
            LogFile.write(traceback.format_exc())
            self.events.put(('error', f"{type(e).__name__}: {e}"))
        finally:
            self.running = False
            self._schedule(settings)
