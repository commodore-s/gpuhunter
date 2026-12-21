"""The daemon's socket: clients are greeted, everyone gets every message, a
client that stops reading holds nobody up, and a crashed daemon's socket is replaced."""
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ipc
from ipc import AlreadyRunning, Client, Server, socket_candidates

needs_unix_sockets = unittest.skipUnless(hasattr(socket, 'AF_UNIX'), 'this platform has no Unix sockets')


def hello():
    return {'type': 'hello'}


@needs_unix_sockets
class ServerAndClients(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'gpuhunter.sock'
        self.commands = []
        self.server = Server(self.path, hello, handler=self.command)
        self.server.start()
        self.addCleanup(self.server.stop)

    def command(self, cmd, reply):
        self.commands.append(cmd)
        if cmd.get('cmd') == 'explode':
            raise RuntimeError('a bug in a command')
        reply({'type': 'reply', 'cmd': cmd.get('cmd'), 'ok': True})

    def connect(self):
        """A client, already greeted: the daemon registers a client only once it
        has said hello, so nothing can be broadcast to one before that."""
        client = Client(self.path)
        self.addCleanup(client.close)
        self.assertEqual(client.recv(5), {'type': 'hello'})
        return client

    def test_hello_is_the_first_message(self):
        with Client(self.path) as fresh:
            self.assertEqual(fresh.recv(5), {'type': 'hello'})
        self.connect()

    def test_socket_is_for_its_user_alone(self):
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)

    def test_every_client_gets_every_message(self):
        first, second = self.connect(), self.connect()
        self.server.send({'type': 'log', 'text': 'a'})
        self.server.send({'type': 'status', 'paused': True})
        for client in (first, second):
            self.assertEqual([client.recv(5), client.recv(5)],
                             [{'type': 'log', 'text': 'a'}, {'type': 'status', 'paused': True}])

    def test_log_lines_are_remembered_for_clients_that_come_later(self):
        self.server.log('first')
        self.server.log('second')
        self.assertEqual([m['text'] for m in self.server.history], ['first', 'second'])

    def test_a_command_reaches_the_handler_and_its_reply_only_its_sender(self):
        first, second = self.connect(), self.connect()
        first.send('pause')
        self.assertEqual(first.recv(5), {'type': 'reply', 'cmd': 'pause', 'ok': True})
        self.assertIsNone(second.recv(0.3))
        self.assertEqual(self.commands, [{'cmd': 'pause'}])

    def test_ask_keeps_what_arrived_before_the_reply(self):
        client = self.connect()
        self.server.send({'type': 'log', 'text': 'meanwhile'})
        self.assertEqual(client.ask('pause'), {'type': 'reply', 'cmd': 'pause', 'ok': True})
        self.assertEqual(client.recv(5), {'type': 'log', 'text': 'meanwhile'})

    def test_garbled_command_is_refused_and_the_client_stays_connected(self):
        client = self.connect()
        client.sock.sendall(b'not json\n')
        reply = client.recv(5)
        self.assertEqual((reply['type'], reply['ok']), ('reply', False))
        client.send('check_now')
        self.assertTrue(client.recv(5)['ok'])

    def test_a_crashing_command_is_reported_and_the_client_stays_connected(self):
        client = self.connect()
        client.send('explode')
        reply = client.recv(5)
        self.assertEqual((reply['type'], reply['cmd'], reply['ok']), ('reply', 'explode', False))
        self.assertIn('RuntimeError', reply['error'])
        client.send('pause')
        self.assertTrue(client.recv(5)['ok'])

    def test_client_that_stops_reading_is_let_go(self):
        silent = self.connect()
        for conn in list(self.server.clients.values()):
            # A tiny send buffer, so the daemon's writes to `silent` back up
            # instead of vanishing into the kernel's buffer.
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        quick = self.connect()
        self.server.max_queue = 5
        for i in range(40):  # quick reads as it goes; silent never does
            text = f'{i:04d}' + 'x' * 4000
            self.server.send({'type': 'log', 'text': text})
            self.assertEqual(quick.recv(5), {'type': 'log', 'text': text})
        self.assertEqual(len(self.server.clients), 1)  # silent was let go; quick stays
        with self.assertRaises(ConnectionError):  # rather than queued for ever
            while True:
                silent.recv(5)


@needs_unix_sockets
class SocketFile(unittest.TestCase):
    def test_one_left_behind_by_a_crash_is_replaced(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'gpuhunter.sock'
            orphan = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # a daemon that died
            orphan.bind(str(path))
            orphan.close()
            server = Server(path, hello)
            server.start()
            with Client(path) as client:
                self.assertEqual(client.recv(5), {'type': 'hello'})
            server.stop()
            self.assertFalse(path.exists())

    def test_a_live_daemon_is_left_alone(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'gpuhunter.sock'
            first = Server(path, hello)
            first.start()
            try:
                with self.assertRaises(AlreadyRunning):
                    Server(path, hello).start()
                with Client(path) as client:
                    self.assertEqual(client.recv(5), {'type': 'hello'})  # still serving
            finally:
                first.stop()


@needs_unix_sockets
class ClientWithoutDaemon(unittest.TestCase):
    def test_no_daemon_is_reported_at_once(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ipc.NotRunning):
                Client(Path(d) / 'nothing.sock')


class WhereTheSocketIs(unittest.TestCase):
    HOME = Path.home() / '.cache' / 'gpuhunter.sock'

    def test_without_a_run_dir_it_is_in_the_home_folder(self):
        with mock.patch.dict(os.environ):
            for key in ('GPUHUNTER_SOCKET', 'XDG_RUNTIME_DIR'):
                os.environ.pop(key, None)
            self.assertEqual(socket_candidates(), [self.HOME])

    def test_clients_look_in_the_run_dir_then_the_home_folder(self):
        with tempfile.TemporaryDirectory() as d:
            run_dir = Path(d) / 'gpuhunter.sock'
            with mock.patch.dict(os.environ):
                for key in ('GPUHUNTER_SOCKET', 'XDG_RUNTIME_DIR'):
                    os.environ.pop(key, None)
                os.environ['XDG_RUNTIME_DIR'] = d
                self.assertEqual(socket_candidates(), [run_dir, self.HOME])
                os.environ['GPUHUNTER_SOCKET'] = '/tmp/elsewhere.sock'
                self.assertEqual(socket_candidates(), [Path('/tmp/elsewhere.sock'), run_dir, self.HOME])
                self.assertEqual(ipc.socket_path(), Path('/tmp/elsewhere.sock'))


if __name__ == '__main__':
    unittest.main()
