"""daemon.py end to end, over a real socket: clients see what the worker logs and
reports, and their orders reach the worker. Only the check itself is faked."""
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import daemon
import ipc
import monitor
import storage
from common import Listing
from ipc import Client

CONFIG = {'settings': {'check_interval_minutes': 15}, 'retailers': [], 'watchlist': []}
DEAL = Listing('GPU', 'shop.test', 'Some GPU', 'https://shop.test/p/1', 999.0, '$999.00', True)


def until(client, wanted, timeout=10):
    """Every message up to and including the first one of type `wanted`."""
    seen, deadline = [], time.monotonic() + timeout
    while time.monotonic() < deadline:
        message = client.recv(deadline - time.monotonic())
        if message is None:
            break
        seen.append(message)
        if message.get('type') == wanted:
            return seen
    raise AssertionError(f'no "{wanted}" message arrived; got {[m.get("type") for m in seen]}')


def for_a_moment(client, seconds=1.0):
    """Whatever arrives, until `seconds` pass without a message."""
    seen = []
    while (message := client.recv(seconds)) is not None:
        seen.append(message)
    return seen


def wait_for(cond, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not cond():
        time.sleep(0.05)
    return cond()


@unittest.skipUnless(hasattr(socket, 'AF_UNIX'), 'this platform has no Unix sockets')
class DaemonOverSocket(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        self.data_dir, self.sock = d, d / 'gpuhunter.sock'
        for name, value in (('LOG_FILE', d / 'history.csv'), ('STATE_FILE', d / 'state.json'),
                            ('CONFIG_FILE', d / 'config.json'), ('DATA_DIR', d)):
            patcher = mock.patch.object(storage, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.config, self.runs, self.in_pass = CONFIG, 0, None
        for patcher in (mock.patch.object(monitor, 'run_once', self.fake_pass),
                        mock.patch.object(storage, 'load_config', lambda: self.config)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_pass(self, config, state, notifier, should_stop=lambda: False, **kwargs):
        self.runs += 1
        monitor.log('the engine says hello')
        if self.in_pass:
            self.in_pass(should_stop)
        notifier.on_alert(DEAL, 'restock', 'Back in stock')
        return {'listings': [], 'alerts': [], 'stopped': should_stop()}  # as the real engine reports it

    def start(self, auto_start=False):
        self.daemon = daemon.Daemon(path=self.sock, load_config=lambda: self.config)
        self.thread = threading.Thread(target=self.daemon.run,
                                       kwargs={'auto_start': auto_start, 'settings': self.config['settings']},
                                       daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        for _ in range(200):  # until it is listening
            try:
                self.client = Client(self.sock)
                self.hello = self.client.recv(5)  # the greeting comes before anything else
                return self.client
            except ipc.NotRunning:
                time.sleep(0.05)
        self.fail('the daemon never started listening')

    def stop(self):
        self.daemon.quit.set()
        self.thread.join(10)

    # ------------------------------------------------------------------ tests
    def test_hello_gives_the_status_the_last_results_and_the_data_folder(self):
        self.start()
        hello = self.hello
        self.assertEqual(hello['type'], 'hello')
        self.assertEqual((hello['status']['paused'], hello['status']['running']), (True, False))
        self.assertEqual(hello['status']['interval_minutes'], 15)  # settled before anyone could connect
        self.assertEqual(hello['state'], {'listings': {}, 'health': {}, 'alert_history': []})
        self.assertEqual((hello['data_dir'], hello['history_file'], hello['config_file']),
                         (str(self.data_dir), str(self.data_dir / 'history.csv'),
                          str(self.data_dir / 'config.json')))
        self.assertIsInstance(hello['log'], list)

    def test_the_daemons_own_log_lines_reach_clients(self):
        client = self.start()
        # Said once at start-up: a client already connected hears it live, one that
        # connects a moment later finds it in the log its greeting carries.
        heard = [m['text'] for m in self.hello['log']]
        heard += [m['text'] for m in for_a_moment(client) if m['type'] == 'log']
        self.assertTrue(any('running in the background' in text for text in heard), heard)
        client.ask('check_now')
        line = next(m for m in until(client, 'status') if m['type'] == 'log')
        self.assertEqual(line['text'], 'the engine says hello')
        self.assertIsInstance(line['ts'], float)

    def test_a_check_ordered_by_a_client_runs_and_its_events_arrive_in_order(self):
        client = self.start()
        reply = client.ask('check_now')
        self.assertEqual((reply['ok'], reply['cmd']), (True, 'check_now'))
        seen = until(client, 'status')
        kept = [m for m in seen if not (m['type'] == 'log' and m['text'] != 'the engine says hello')]
        self.assertEqual([m['type'] for m in kept], ['pass_started', 'log', 'alert', 'pass_done', 'status'])
        self.assertEqual(kept[1]['text'], 'the engine says hello')
        alert = kept[2]
        self.assertEqual((alert['kind'], alert['reason'], alert['listing']['url'], alert['listing']['price']),
                         ('restock', 'Back in stock', 'https://shop.test/p/1', 999.0))
        self.assertEqual((kept[3]['count'], kept[3]['alerts'], kept[3]['stopped']), (0, 0, False))
        self.assertEqual((kept[4]['running'], kept[4]['paused'], kept[4]['interval_minutes']),
                         (False, True, 15))
        self.assertEqual(self.runs, 1)

    def test_pause_and_resume_are_reported_to_everyone(self):
        client = self.start()
        self.assertTrue(client.ask('pause')['ok'])
        self.assertTrue(until(client, 'status')[-1]['paused'])
        self.assertTrue(client.ask('resume')['ok'])
        self.assertFalse(until(client, 'status')[-1]['paused'])
        client.ask('pause')  # resumed, it would check two seconds later

    def test_stop_ends_the_check_in_progress(self):
        client = self.start()
        self.in_pass = lambda should_stop: self.assertTrue(wait_for(should_stop))
        client.send('check_now')
        until(client, 'pass_started')
        self.assertTrue(client.ask('stop')['ok'])
        self.assertTrue(until(client, 'pass_done')[-1]['stopped'])

    def test_new_interval_applies_at_once(self):
        client = self.start()
        self.config = {'settings': {'check_interval_minutes': 45}}
        self.assertTrue(client.ask('reschedule')['ok'])
        self.assertEqual(until(client, 'status')[-1]['interval_minutes'], 45)

    def test_config_is_served_and_a_broken_one_is_reported_not_fatal(self):
        client = self.start()
        self.assertEqual(client.ask('get_config')['config'], CONFIG)
        self.daemon.load_config = mock.Mock(side_effect=storage.ConfigError('config.json is not valid JSON'))
        reply = client.ask('get_config')
        self.assertEqual((reply['ok'], reply['error']), (False, 'config.json is not valid JSON'))
        self.assertTrue(client.ask('status')['ok'])  # still serving

    def test_unknown_command_is_refused(self):
        reply = self.start().ask('teleport')
        self.assertEqual((reply['ok'], reply['cmd']), (False, 'teleport'))
        self.assertIn('unknown command', reply['error'])

    def test_quit_stops_the_daemon_and_its_clients_see_the_end_of_the_stream(self):
        client = self.start()
        self.assertTrue(client.ask('quit')['ok'])
        self.thread.join(10)
        self.assertFalse(self.thread.is_alive())
        self.assertFalse(self.sock.exists())
        with self.assertRaises(ConnectionError):  # the last thing a client sees
            while True:
                client.recv(5)


if __name__ == '__main__':
    unittest.main()
