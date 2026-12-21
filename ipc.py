"""The daemon (daemon.py) and its clients talk over a Unix socket: one JSON
object per line, UTF-8. Standard library only.

Where: GPUHUNTER_SOCKET if set, else XDG_RUNTIME_DIR when the login provides it
(/run/user/1000 with systemd), else ~/.cache. Every login of the same user and
that user's systemd units see the same place, so a client needs no set-up to
find the daemon. The socket is readable by its owner alone: only the same user
(and root) can connect.

Server -> client, each {"type": ...}:
    hello     {status, state, log, data_dir, history_file, config_file}
                                                              first message after connecting;
                                                              log: the log messages so far
    log       {ts, text}                                     everything the engine logs
    status    {running, paused, next_run_at, interval_minutes}
    pass_started
    pass_done {count, alerts, stopped, state}                state: all of the new state.json
    alert     {listing, kind, reason}                        one per new deal
    notice / error {text}
    reply     {cmd, ok, error}                               the answer to a command, to its sender
Client -> server, {"cmd": ...}:
    check_now   pause   resume   stop (end the check in progress)
    reschedule  (settings were edited: apply the new interval now)
    get_config  (the reply carries `config`)     status (the reply carries `status`)
    quit        (stop the daemon, the same as SIGTERM)
"""
import json
import os
import queue
import socket
import threading
import time
from collections import deque
from pathlib import Path

LOG_HISTORY = 200        # log lines a client that connects later still gets to see
CLIENT_QUEUE_MAX = 1000  # messages a client may fall behind by; further behind, it is let go

APP = 'gpuhunter'


class NotRunning(ConnectionError):
    """Nothing is listening on the socket."""


class AlreadyRunning(OSError):
    """Another daemon is already listening there."""


def _run_dir():
    run_dir = os.environ.get('XDG_RUNTIME_DIR')
    return Path(run_dir) if run_dir and Path(run_dir).is_dir() else None


def socket_path():
    """Where the daemon listens."""
    override = os.environ.get('GPUHUNTER_SOCKET')
    if override:
        return Path(override)
    run_dir = _run_dir()
    return run_dir / f'{APP}.sock' if run_dir else Path.home() / '.cache' / f'{APP}.sock'


def socket_candidates():
    """Where a client looks for the daemon, best first: the daemon's own choice,
    then the other spot (a client started outside a login session may lack
    XDG_RUNTIME_DIR while the daemon, a systemd unit, has it)."""
    run_dir = _run_dir()
    paths = [socket_path()]
    for path in (run_dir / f'{APP}.sock' if run_dir else None, Path.home() / '.cache' / f'{APP}.sock'):
        if path is not None and path not in paths:
            paths.append(path)
    return paths


def _line(message):
    # default=str: one unexpected value must not stop every client's stream.
    return json.dumps(message, ensure_ascii=False, default=str) + '\n'


def _is_listening(path):
    """True if something accepts connections on this socket file."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(2)
            probe.connect(str(path))
        return True
    except OSError:
        return False


def _knock(path):
    """Connect and go away: wakes an accept() waiting on the socket."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(2)
            probe.connect(str(path))
    except OSError:
        pass


class Server:
    """Accepts clients on a Unix socket and sends each of them every message
    given to send() / log(). Each client has its own queue and writer thread,
    so one that stopped reading (a laptop that went to sleep over SSH) holds up
    neither the others nor the engine.
    hello(): builds the first message a new client gets.
    handler(cmd, reply): gets each command; reply(message) answers that client alone.
    """

    def __init__(self, path, hello, handler=None):
        self.path = Path(path)
        self.hello = hello
        self.handler = handler
        self.max_queue = CLIENT_QUEUE_MAX
        self.history = deque(maxlen=LOG_HISTORY)   # the log lines so far, for hello
        self.clients = {}                          # queue -> connection
        self._lock = threading.Lock()
        self._sock = None
        self._inode = None
        self._accept_thread = None
        self._stopping = threading.Event()

    def start(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            if _is_listening(self.path):
                raise AlreadyRunning(f'GPU Hunter is already running (listening on {self.path})')
            self.path.unlink()  # left behind by a crash
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(self.path))
        self._inode = os.stat(self.path).st_ino
        os.chmod(self.path, 0o600)
        self._sock.listen(16)
        self._sock.settimeout(0.5)  # so stop() is noticed while accept() waits
        self._stopping.clear()
        self._accept_thread = threading.Thread(target=self._accept, name='clients', daemon=True)
        self._accept_thread.start()

    def stop(self):
        """Close the socket and every connection. Clients see the end of the stream."""
        self._stopping.set()
        _knock(self.path)  # so accept() returns now instead of at its next poll
        if self._accept_thread:
            self._accept_thread.join(timeout=3)
            self._accept_thread = None
        for q in list(self.clients):
            self._drop(q)
        if self._sock:
            self._sock.close()
            self._sock = None
        # Only our own file: a daemon that started after us must keep its socket.
        try:
            if os.stat(self.path).st_ino == self._inode:
                self.path.unlink()
        except OSError:
            pass

    def send(self, message):
        """Queue a message (a dict) for every client."""
        data = _line(message)
        with self._lock:
            targets = list(self.clients)
        for q in targets:
            if q.qsize() >= self.max_queue:
                self._drop(q)  # too far behind to catch up: let it go
            else:
                q.put(data)

    def log(self, text):
        message = {'type': 'log', 'ts': time.time(), 'text': text}
        self.history.append(message)  # the same message, for the greeting of clients to come
        self.send(message)

    # ------------------------------------------------------------------ internals
    def _accept(self):
        while not self._stopping.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            if self._stopping.is_set():  # the knock from stop()
                conn.close()
                break
            conn.settimeout(None)
            self._take(conn)

    def _take(self, conn):
        q = queue.Queue()
        try:
            first = _line(self.hello())
        except Exception as e:  # a client that can't be greeted can't be helped
            conn.sendall(_line({'type': 'hello', 'error': str(e)}).encode('utf-8'))
            conn.close()
            return
        q.put(first)  # greeted before anyone can broadcast to it: hello always comes first
        with self._lock:
            self.clients[q] = conn
        threading.Thread(target=self._read, args=(conn, q), name='commands', daemon=True).start()
        threading.Thread(target=self._write, args=(conn, q), name='client', daemon=True).start()

    def _write(self, conn, q):
        try:
            while True:
                data = q.get()
                if data is None:
                    return
                conn.sendall(data.encode('utf-8'))
        except OSError:
            pass
        finally:
            self._drop(q)

    def _read(self, conn, q):
        """The client's commands, one per line, until it disconnects."""
        try:
            with conn.makefile('r', encoding='utf-8') as lines:
                for line in lines:
                    try:
                        cmd = json.loads(line)
                        if not isinstance(cmd, dict):
                            raise ValueError('not a JSON object')
                    except ValueError as e:
                        self._offer(q, _line({'type': 'reply', 'cmd': None, 'ok': False,
                                              'error': f'bad command: {e}'}))
                        continue
                    if self.handler:
                        try:
                            self.handler(cmd, lambda msg, q=q: self._offer(q, _line(msg)))
                        except Exception as e:  # a bug in a command must not cost the client its connection
                            self._offer(q, _line({'type': 'reply', 'cmd': cmd.get('cmd'), 'ok': False,
                                                  'error': f'{type(e).__name__}: {e}'}))
        except (OSError, UnicodeDecodeError):
            pass
        finally:
            self._drop(q)

    def _offer(self, q, data):
        if q.qsize() < self.max_queue:
            q.put(data)

    def _drop(self, q):
        """Forget a client and close its connection. Safe to call more than once."""
        with self._lock:
            conn = self.clients.pop(q, None)
        q.put(None)  # ends its writer thread
        if conn is None:
            return
        try:
            conn.shutdown(socket.SHUT_RDWR)  # wakes a reader waiting for a command
        except OSError:
            pass
        conn.close()


class Client:
    """One client's connection to the daemon.
    recv(timeout=None): the next message as a dict, or None if none came in time.
    send(cmd, **args):  a command.
    ask(cmd, **args):   a command's reply; messages that arrive before it are kept for recv().
    NotRunning is raised at once when no daemon is listening."""

    def __init__(self, path=None):
        self.path = None
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        tried = [Path(path)] if path else socket_candidates()
        for candidate in tried:
            try:
                self.sock.connect(str(candidate))
                self.path = candidate
                break
            except OSError:
                pass
        if self.path is None:
            self.sock.close()
            where = ', '.join(str(p) for p in tried)
            raise NotRunning(f"GPU Hunter isn't running (nothing listens on {where})")
        self._buffer = b''
        self._pending = deque()
        self._lock = threading.Lock()

    def close(self):
        self.sock.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def send(self, cmd, **args):
        with self._lock:
            self.sock.sendall(_line({'cmd': cmd, **args}).encode('utf-8'))

    def recv(self, timeout=None):
        return self._pending.popleft() if self._pending else self._read(timeout)

    def _read(self, timeout=None):
        """The next message from the socket, or None if none came in time."""
        self.sock.settimeout(timeout)
        while b'\n' not in self._buffer:
            try:
                chunk = self.sock.recv(65536)
            except TimeoutError:
                return None
            if not chunk:
                raise ConnectionError('GPU Hunter stopped (the connection was closed)')
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b'\n')
        return json.loads(line)

    def ask(self, cmd, timeout=10, **args):
        self.send(cmd, **args)
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            message = self._read(left) if left > 0 else None
            if message is None:
                raise TimeoutError(f'GPU Hunter did not answer "{cmd}"')
            if message.get('type') == 'reply' and message.get('cmd') == cmd:
                return message
            self._pending.append(message)
