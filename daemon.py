"""GPU Hunter as a background service: the engine runs here, forever, with no
window. Clients attach over a local socket (ipc.py) to watch and give orders.

    python daemon.py                 # until stopped; Ctrl+C and SIGTERM stop it cleanly
    GPUHUNTER_DATA=~/.local/share/gpuhunter python daemon.py

Everything it logs goes to standard output, where systemd's journal keeps it:
    journalctl --user -u gpuhunter -f
The README has the systemd unit and the set-up steps.
"""
import os
import queue
import threading
from dataclasses import asdict

import storage
from common import add_log_sink, log, remove_log_sink, stop_on_signal
from ipc import AlreadyRunning, Server, socket_path
from worker import Worker

STOP_TIMEOUT_S = 170  # "stop" waits for the store being read: a minute or two at the most


class Daemon:
    """Joins the worker to the socket: everything the worker logs or reports
    goes to every client, and clients' commands go to the worker. Both go
    through the worker's one queue, so clients see it all in order."""

    def __init__(self, path=None, load_config=storage.load_config):
        self.load_config = load_config
        # The last check's results, for clients that connect before the next one.
        self.state = storage.load_state()
        self.quit = threading.Event()  # "quit" from a client, or a signal: run() returns
        self.events = queue.Queue()
        self.worker = Worker(self.events)
        self.server = Server(path or socket_path(), hello=self.hello, handler=self.handle)
        self._sink = lambda message: self.events.put(('log', message))

    def hello(self):
        return {'type': 'hello', 'status': self.worker.status(), 'state': self.state,
                'log': list(self.server.history), 'data_dir': str(storage.DATA_DIR),
                'history_file': str(storage.LOG_FILE), 'config_file': str(storage.CONFIG_FILE),
                'pid': os.getpid()}

    def handle(self, cmd, reply):
        """A client's command. Every command gets exactly one reply, to its sender."""
        name, result, error = cmd.get('cmd'), {}, None
        try:
            if name == 'get_config':
                result['config'] = self.load_config()
            elif name == 'status':
                result['status'] = self.worker.status()
            elif name == 'check_now':
                self.worker.check_now()
            elif name == 'pause':
                self.worker.set_paused(True)
            elif name == 'resume':
                self.worker.set_paused(False)
            elif name == 'stop':
                self.worker.stop_current()
            elif name == 'reschedule':
                self.worker.reschedule(self.load_config()['settings'])
            elif name == 'quit':
                self.quit.set()
            else:
                raise ValueError(f'unknown command {name!r}')
        except (storage.ConfigError, ValueError) as e:
            error = str(e)
        reply({'type': 'reply', 'cmd': name, 'ok': error is None, 'error': error, **result})

    def run(self, auto_start=True, settings=None):
        """Serve until quit (a signal, or a client's "quit"), then stop the worker."""
        self.worker.arm(auto_start, settings)  # its status is settled before a client can ask
        self.server.start()
        add_log_sink(self._sink)
        pump = threading.Thread(target=self._pump, name='events', daemon=True)
        pump.start()
        self.worker.thread.start()
        log(f"[*] GPU Hunter is running in the background (pid {os.getpid()}), "
            f"keeping its files in {storage.DATA_DIR}")
        try:
            self.quit.wait()
            log('[*] Stopping: a check in progress ends after its current store.')
            self.worker.shutdown()
            self.worker.thread.join(timeout=STOP_TIMEOUT_S)
        finally:
            remove_log_sink(self._sink)
            self.events.put((None, None))
            pump.join(timeout=5)
            self.server.stop()
        log('[*] Stopped.')

    def _pump(self):
        """The worker's events, in order, to every client."""
        while True:
            kind, data = self.events.get()
            if kind is None:
                return
            try:
                if kind == 'log':
                    self.server.log(data)
                elif kind == 'status':
                    self.server.send({'type': 'status', **data})
                elif kind == 'pass_started':
                    self.server.send({'type': 'pass_started'})
                elif kind == 'pass_done':
                    self.state = data['state']
                    self.server.send({'type': 'pass_done', **data})
                elif kind == 'alert':
                    listing, deal, reason = data
                    self.server.send({'type': 'alert', 'listing': asdict(listing),
                                      'kind': deal, 'reason': reason})
                elif kind in ('notice', 'error'):
                    self.server.send({'type': kind, 'text': data})
            except Exception as e:  # one malformed event must not silence every client
                self.server.send({'type': 'error', 'text': f'daemon: could not forward a {kind} event: {e}'})


def main():
    try:
        settings = storage.load_config()['settings']
    except storage.ConfigError as e:
        log(f"[!] {e}")  # the worker reports it on every check as well; clients can still connect
        settings = {}
    try:
        storage.sync_store_defaults()  # store fixes shipped in this version
    except (storage.ConfigError, OSError) as e:
        log(f'[!] Could not update store settings: {e}')
    try:
        daemon = Daemon()
    except storage.ConfigError as e:
        raise SystemExit(f"[-] {e}")
    stop_on_signal(daemon.quit)
    try:
        daemon.run(auto_start=settings.get('auto_start', True), settings=settings)
    except AlreadyRunning as e:
        raise SystemExit(f'[-] {e}')


if __name__ == '__main__':
    main()
