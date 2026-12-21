"""tui.py: the row-building on its own, then the screen driven headlessly against a
real daemon over a real socket (only the check itself is faked)."""
import asyncio
import contextlib
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from rich.text import Text
from textual.coordinate import Coordinate
from textual.widgets import DataTable
from textual.widgets.data_table import ColumnKey

import daemon
import monitor
import storage
import tui
from common import Listing
from ipc import Client, NotRunning

DEAL = Listing('GPU', 'shop.test', 'Some GPU', 'https://shop.test/a', 999.0, '$999.00', True)
CONFIG = {
    'settings': {'check_interval_minutes': 15, 'discord_webhook_url': 'https://discord.test/hook',
                 'quiet_start': '23:00', 'quiet_end': '07:00'},
    'retailers': [{'name': 'newegg', 'item_selector': '.a', 'result_price_selector': '.p',
                   # Markup tags in a note must stay literal: the screen shows text, never reads it as markup.
                   '_status': 'verified [b]2026-12-15[/b] [1]'},
                  {'name': 'msi', 'enabled': False, 'interval_minutes': 30, 'item_selector': '.a',
                   'price_selector': '.p'}],
    'watchlist': [{'name': 'GPU', 'query': 'gpu', 'max_price': 1000},
                  {'name': 'GPU2', 'query': 'gpu2', 'enabled': False}],
}


def listing(url, price, in_stock, name, item='GPU', seen='2026-12-21 10:00:00'):
    return {'item': item, 'store': 'newegg', 'retailer': 'shop.test', 'name': name, 'url': url,
            'price': price, 'in_stock': in_stock, 'last_seen': seen}


STATE = {
    'listings': {'a': listing('https://shop.test/a', 999.0, True, 'Some GPU'),
                 'b': listing('https://shop.test/b', 899.0, False, 'Other GPU'),
                 # Cheaper than the real best, and in stock: only the fact that its store's
                 # latest search didn't have it keeps it from being "the cheapest in stock".
                 'old': listing('https://shop.test/old', 799.0, True, 'Old GPU', seen='2026-12-20 09:00:00'),
                 'c': listing('https://shop.test/c', 5.0, True, 'Tiny GPU', item='GPU2')},
    'health': {'newegg / GPU': {'failures': 0, 'last_checked': '2026-12-21 10:00:00', 'last_matched': 3,
                                'last_ok': '2026-12-21 10:00:00'}},
    'alert_history': [{'time': '2026-12-21 09:00:00', 'kind': 'restock', 'reason': 'Back in stock', 'item': 'GPU',
                       'retailer': 'shop.test', 'name': 'Some GPU', 'url': 'https://shop.test/a', 'price': 999.0}],
    'last_pass': '2026-12-21 10:00:00',
}


def text_of(widget):
    """What a Label or Static shows, as plain text."""
    content = widget.render()
    return content.plain if hasattr(content, 'plain') else str(content)


def cell(table, row, column):
    """A table cell's text, styled or not."""
    value = table.get_cell_at(Coordinate(row, column))
    return value.plain if hasattr(value, 'plain') else str(value)


def style_of(table, row, column):
    """A table cell's style, without the link on it."""
    return str(table.get_cell_at(Coordinate(row, column)).style).split(' link')[0]


class PlainHelpers(unittest.TestCase):
    def test_status_text(self):
        paused = {'running': False, 'paused': True, 'next_run_at': None}
        self.assertEqual(tui.status_text(paused), 'Paused - press Resume or Check now')
        self.assertEqual(tui.status_text({'running': True, 'paused': False}, job='newegg / GPU'),
                         'Checking…  newegg / GPU')
        now = time.time()
        self.assertEqual(tui.status_text({'running': False, 'paused': False, 'next_run_at': now + 125}, now=now),
                         'Next check in 2:05')
        self.assertEqual(tui.status_text({'running': False, 'paused': False, 'next_run_at': None}), 'Idle')

    def test_dashboard_order_and_colours(self):
        rows, summary = tui.dashboard_rows(STATE)
        # By item, in stock first, cheapest first; the stale listing hidden.
        self.assertEqual([r.values[2] for r in rows], ['Some GPU', 'Other GPU', 'Tiny GPU'])
        self.assertEqual([r.style for r in rows], ['bold yellow', 'grey58', 'bold yellow'])
        self.assertEqual(rows[0].values, ('GPU', 'shop.test', 'Some GPU', '$999.00', 'In stock', '2026-12-21 10:00:00'))
        self.assertEqual(rows[0].url, 'https://shop.test/a')
        self.assertEqual(summary, 'Cheapest in stock:   GPU: $999.00 at shop.test     GPU2: $5.00 at shop.test')

    def test_dashboard_filters(self):
        rows, _ = tui.dashboard_rows(STATE, in_stock_only=True)
        self.assertEqual([r.values[2] for r in rows], ['Some GPU', 'Tiny GPU'])
        rows, _ = tui.dashboard_rows(STATE, item='GPU2')
        self.assertEqual([r.values[2] for r in rows], ['Tiny GPU'])
        rows, summary = tui.dashboard_rows(STATE, hide_stale=False)
        # Shown, greyed out, and never "the cheapest" although it is the cheapest in stock:
        # its store's latest search didn't have it.
        self.assertEqual([r.values[2] for r in rows], ['Old GPU', 'Some GPU', 'Other GPU', 'Tiny GPU'])
        self.assertEqual([r.style for r in rows], ['grey50', 'bold yellow', 'grey58', 'bold yellow'])
        self.assertEqual(summary,
                         'Cheapest in stock:   GPU: $999.00 at shop.test     GPU2: $5.00 at shop.test')
        _, summary = tui.dashboard_rows({'listings': {}, 'health': {}})
        self.assertIn('No results yet', summary)
        rows, summary = tui.dashboard_rows(STATE, in_stock_only=True, item='no such item')
        self.assertEqual(rows, [])
        self.assertIn('No results yet. Add an item to the watchlist', summary)

    def test_store_status(self):
        config = {'retailers': [{'name': 'newegg', '_status': 'verified'}, {'name': 'msi', 'enabled': False},
                                {'name': 'slow', 'interval_minutes': 90}]}
        health = {'newegg / GPU': {'failures': 0, 'last_matched': 3, 'last_checked': '2026-12-21 10:00:00'},
                  'msi / GPU': {'failures': 4, 'last_error': 'Access Denied'}}
        rows, notes = tui.store_rows(config, {'health': health})
        self.assertEqual([r.values for r in rows], [
            ('x', 'newegg', 'each check', 'OK', 3, '2026-12-21 10:00:00'),
            ('', 'msi', 'each check', 'Off', 0, ''),
            ('x', 'slow', '90 min', 'Not checked yet', '', '')])
        self.assertEqual([r.style for r in rows], ['green', 'grey50', ''])
        self.assertEqual(notes, {'0': 'verified', '1': '', '2': ''})
        health['newegg / GPU'] = {'failures': 4, 'last_error': 'Access Denied'}
        health['msi / GPU'] = {'failures': 0, 'last_unloaded': 2}
        rows, _ = tui.store_rows(config, {'health': health})
        self.assertEqual((rows[0].values[3], rows[0].style), ('Problem x4: Access Denied', 'red'))
        self.assertEqual((rows[1].values[3], rows[1].style), ('Off', 'grey50'))

    def test_settings_never_show_the_webhook(self):
        text = tui.settings_text(CONFIG, '/data', '/data/price_history.csv').plain
        self.assertIn('Discord webhook  set', text)
        self.assertNotIn('discord.test', text)
        self.assertIn('Check every  15 minutes', text)
        self.assertIn('Quiet hours  23:00 to 07:00', text)
        self.assertIn('Data folder  /data', text)
        config = {'settings': {'check_interval_minutes': 0}}
        self.assertIn('Quiet hours  off', tui.settings_text(config, '/data', '/x').plain)

    def test_editor_choice(self):
        with mock.patch.dict(os.environ, {'EDITOR': 'code -w'}):
            self.assertEqual(tui.default_editor(), 'code -w')
        with mock.patch.dict(os.environ, {'EDITOR': '', 'VISUAL': 'vi'}):
            self.assertEqual(tui.default_editor(), 'vi')
        with mock.patch.dict(os.environ, {'EDITOR': '', 'VISUAL': ''}), \
                mock.patch.object(tui.shutil, 'which', lambda name: name == 'nano'):
            self.assertEqual(tui.default_editor(), 'nano')
        with mock.patch.dict(os.environ, {'EDITOR': '', 'VISUAL': ''}), \
                mock.patch.object(tui.shutil, 'which', lambda name: False):
            self.assertEqual(tui.default_editor(), '')

    def test_main_prints_the_last_link_with_a_plain_print(self):
        # Not through Rich: that would fold a link longer than the screen into a broken one.
        link = 'https://shop.test/a/' + 'x' * 300
        with mock.patch.object(tui, 'Client', return_value=mock.Mock()), \
                mock.patch.object(tui.GpuHunterApp, 'run', autospec=True, side_effect=lambda app: app.exit(link)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(tui.main(), 0)
        self.assertEqual(out.getvalue(), f'Link: {link}\n')
        with mock.patch.object(tui, 'Client', return_value=mock.Mock()), \
                mock.patch.object(tui.GpuHunterApp, 'run', autospec=True), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            tui.main()  # nothing copied: nothing printed
        self.assertEqual(out.getvalue(), '')


@unittest.skipUnless(hasattr(socket, 'AF_UNIX'), 'this platform has no Unix sockets')
class TuiOverSocket(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        self.data_dir, self.sock = d, d / 'gpuhunter.sock'
        self.config = json.loads(json.dumps(CONFIG))
        self.runs, self.stopped, self.until_stopped, self.gate = 0, False, False, None
        self.emit_alert, self.fail_pass = True, False
        for patcher in (mock.patch.object(storage, 'LOG_FILE', d / 'history.csv'),
                        mock.patch.object(storage, 'STATE_FILE', d / 'state.json'),
                        mock.patch.object(storage, 'DATA_DIR', d),
                        mock.patch.object(storage, 'CONFIG_FILE', d / 'config.json'),
                        mock.patch.object(storage, 'load_state', lambda: json.loads(json.dumps(STATE))),
                        mock.patch.object(storage, 'load_config', lambda: json.loads(json.dumps(self.config))),
                        mock.patch.object(monitor, 'run_once', self.fake_pass)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.daemon = daemon.Daemon(path=self.sock, load_config=lambda: json.loads(json.dumps(self.config)))
        self.thread = threading.Thread(target=self.daemon.run,
                                       kwargs={'auto_start': False, 'settings': CONFIG['settings']}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_daemon)
        for _ in range(200):  # until it is listening
            try:
                Client(self.sock).close()
                return
            except NotRunning:
                time.sleep(0.05)
        self.fail('the daemon never started listening')

    def fake_pass(self, config, state, notifier, should_stop=lambda: False, **kwargs):
        self.runs += 1
        monitor.log('the engine says hello')
        if self.emit_alert:
            notifier.on_alert(DEAL, 'restock', 'Back in stock')
        if self.fail_pass:
            raise RuntimeError('store exploded')  # the worker reports it; no pass_done follows
        if self.until_stopped:
            deadline = time.monotonic() + 5
            while not should_stop() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.stopped = should_stop()
        elif self.gate is not None:
            self.gate.wait(5)
        return {'listings': [], 'alerts': [], 'stopped': self.stopped}

    def stop_daemon(self):
        self.daemon.quit.set()
        self.thread.join(10)

    async def open(self):
        """The screen, attached, once the daemon has greeted it and answered get_config."""
        self.app = tui.GpuHunterApp(Client(self.sock))
        self.context = self.app.run_test(size=(150, 40), notifications=True)
        self.pilot = await self.context.__aenter__()
        self.addAsyncCleanup(self.context.__aexit__, None, None, None)
        await self.until(lambda: self.app.config is not None)
        return self.pilot

    async def until(self, cond, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not cond():
            await asyncio.sleep(0.02)
        await self.pilot.pause()
        self.assertTrue(cond(), 'the daemon never got this far')

    def status(self):
        return text_of(self.app.query_one('#status'))

    def dash(self):
        """The Dashboard's product names, in the order shown."""
        table = self.app.query_one('#dash')
        return [cell(table, row, 2) for row in range(table.row_count)]

    # ------------------------------------------------------------------ tests
    async def test_the_greeting_fills_every_screen(self):
        await self.open()
        app = self.app
        self.assertEqual(self.status(), 'Paused - press Resume or Check now')
        self.assertEqual((app.query_one('#pause').label, app.query_one('#stop').disabled), ('Resume', True))
        self.assertEqual(text_of(app.query_one('#summary')),
                         'Cheapest in stock:   GPU: $999.00 at shop.test     GPU2: $5.00 at shop.test')
        self.assertEqual(self.dash(), ['Some GPU', 'Other GPU', 'Tiny GPU'])
        table = app.query_one('#dash')
        self.assertEqual(str(table.get_cell_at(Coordinate(0, 3)).style), 'bold yellow link https://shop.test/a')
        alerts = app.query_one('#alerts')
        self.assertEqual(cell(alerts, 0, 1), 'Back in stock')
        stores = app.query_one('#stores')
        self.assertEqual([cell(stores, r, 3) for r in range(stores.row_count)], ['OK', 'Off'])
        self.assertEqual(text_of(app.query_one('#store_note')), 'verified [b]2026-12-15[/b] [1]')
        self.assertEqual(cell(app.query_one('#watchlist'), 0, 2), 'gpu')
        self.assertEqual(text_of(app.query_one('#settings')).count('Discord webhook  set'), 1)
        self.assertNotIn('discord.test', text_of(app.query_one('#settings')))
        await self.pilot.press('4')  # the Log tab fills in when first shown
        await self.until(lambda: len(app.query_one('#log').lines) > 0)
        self.assertEqual(len(app.shown_log), len(app.query_one('#log').lines))

    async def test_check_now_reaches_the_daemon_and_the_screen_follows(self):
        self.gate = threading.Event()
        await self.open()
        await self.pilot.press('c')
        await self.until(lambda: self.runs == 1)
        await self.until(lambda: self.status() == 'Checking…')
        self.assertFalse(self.app.query_one('#stop').disabled)
        self.gate.set()
        await self.until(lambda: len(self.app.toasts) == 1)
        self.assertEqual(self.app.toasts[0], ('Back in stock', 'Some GPU\n$999.00 at shop.test'))
        await self.until(lambda: self.status() == 'Paused - press Resume or Check now')
        self.assertTrue(self.app.query_one('#stop').disabled)
        self.assertTrue(any('the engine says hello' in line for line in self.app.shown_log))
        # A second check: its alert is announced once, and last check's alert is not repeated.
        self.gate.clear()
        await self.pilot.press('c')
        await self.until(lambda: self.runs == 2)
        self.gate.set()
        await self.until(lambda: self.status() == 'Paused - press Resume or Check now' and len(self.app.toasts) == 2)

    async def test_alerts_of_a_check_that_failed_are_not_shown_later(self):
        self.fail_pass = True
        await self.open()
        await self.pilot.press('c')
        await self.until(lambda: [title for title, _ in self.app.toasts] == ['Error'])
        self.assertEqual(self.status(), 'Paused - press Resume or Check now')  # not stuck on "Checking…"
        # The next check ends well and finds nothing new: last check's deals stay unannounced.
        self.fail_pass, self.emit_alert = False, False
        await self.pilot.press('c')
        await self.until(lambda: self.runs == 2 and self.status() == 'Paused - press Resume or Check now')
        await self.pilot.pause()
        self.assertEqual([title for title, _ in self.app.toasts], ['Error'])

    async def test_pause_and_resume_keys(self):
        await self.open()
        await self.pilot.press('p')
        await self.until(lambda: self.status().startswith('Next check in'))
        self.assertEqual(self.app.query_one('#pause').label, 'Pause')
        await self.pilot.press('p')
        await self.until(lambda: self.status() == 'Paused - press Resume or Check now')
        self.assertEqual(self.app.query_one('#pause').label, 'Resume')

    async def test_stop_key_ends_the_check_in_progress(self):
        self.until_stopped = True
        await self.open()
        await self.pilot.press('c')
        await self.until(lambda: self.runs == 1)
        await self.pilot.press('s')
        await self.until(lambda: self.stopped)
        await self.until(lambda: self.status() == 'Paused - press Resume or Check now')

    async def test_filters(self):
        await self.open()
        await self.pilot.press('i')
        await self.until(lambda: self.dash() == ['Some GPU', 'Tiny GPU'])
        await self.pilot.press('i')
        await self.until(lambda: len(self.dash()) == 3)
        await self.pilot.press('h')
        await self.until(lambda: self.dash() == ['Old GPU', 'Some GPU', 'Other GPU', 'Tiny GPU'])
        table = self.app.query_one('#dash')
        self.assertEqual(style_of(table, 0, 3), 'grey50')
        self.assertEqual(style_of(table, 1, 3), 'bold yellow')
        self.app.query_one('#item').value = 'GPU2'
        await self.until(lambda: self.dash() == ['Tiny GPU'])
        self.assertEqual(text_of(self.app.query_one('#summary')), 'Cheapest in stock:   GPU2: $5.00 at shop.test')

    async def test_clicking_a_header_sorts_and_clicking_again_reverses(self):
        await self.open()
        table = self.app.query_one('#dash')
        for expected in (['Tiny GPU', 'Other GPU', 'Some GPU'],   # cheapest first
                         ['Some GPU', 'Other GPU', 'Tiny GPU']):  # then dearest first
            table.post_message(DataTable.HeaderSelected(table, ColumnKey('price'), 3, Text('Price')))
            await self.until(lambda: self.dash() == expected)
        self.assertEqual([style_of(table, r, 3) for r in range(3)],
                         ['bold yellow', 'grey58', 'bold yellow'])  # the colours travel with their rows

    async def test_o_puts_the_link_on_the_clipboard_and_shows_it(self):
        await self.open()
        bar = self.app.query_one('#link_bar')
        self.assertNotIn('visible', bar.classes)  # nothing shown before a link is copied
        self.app.query_one('#dash').focus()
        await self.pilot.press('down')
        await self.pilot.press('o')
        self.assertEqual(self.app.clipboard, 'https://shop.test/b')  # what the terminal is asked to copy
        self.assertIn('visible', bar.classes)
        self.assertTrue(text_of(bar).startswith('Link\nhttps://shop.test/b\n'))  # shown too, to select by hand
        self.assertTrue(any(line.endswith('Link: https://shop.test/b') for line in self.app.shown_log))

    async def test_e_edits_the_config_and_the_daemon_takes_the_new_interval(self):
        await self.open()
        def editor(command):
            self.config['settings']['check_interval_minutes'] = 45  # what saving in the editor does
            return 0
        with mock.patch.dict(os.environ, {'EDITOR': '/fake/editor -w'}), \
                mock.patch('tui.subprocess.call', side_effect=editor) as call:
            await self.pilot.press('e')
            await self.until(lambda: self.app.status['interval_minutes'] == 45)
        call.assert_called_once_with(['/fake/editor', '-w', str(self.data_dir / 'config.json')])
        self.assertIn('Check every  45 minutes', text_of(self.app.query_one('#settings')))

    async def test_leaving_the_screen_leaves_the_daemon_alone(self):
        await self.open()
        await self.pilot.press('q')
        await self.until(lambda: not self.app.is_running)
        self.assertEqual(self.app.return_code, 0)
        self.assertIsNone(self.app.return_value)  # nothing was copied: nothing to print
        self.assertTrue(self.thread.is_alive())
        self.assertTrue(self.sock.exists())

    async def test_leaving_prints_the_last_link_in_the_terminal(self):
        # For terminals that cannot take the clipboard request: in the plain terminal
        # the link is one line, wrapped by the terminal itself, and selects whole.
        await self.open()
        await self.pilot.press('o')
        await self.pilot.press('q')
        await self.until(lambda: not self.app.is_running)
        self.assertEqual(self.app.return_value, 'https://shop.test/a')

    async def test_the_daemon_stopping_ends_the_screen(self):
        await self.open()
        self.daemon.quit.set()
        await self.until(lambda: not self.app.is_running)
        self.assertEqual(self.app.return_code, 1)

    async def test_without_a_daemon_it_says_how_to_start_one(self):
        reason = "GPU Hunter isn't running (nothing listens on /run/user/1000/gpuhunter.sock)"
        app = tui.NotRunningApp(reason)
        async with app.run_test(size=(100, 20)) as pilot:
            text = text_of(app.query_one('#why'))
            self.assertIn(reason, text)
            self.assertIn('systemctl --user start gpuhunter', text)
            await pilot.press('q')
        with mock.patch.object(tui, 'Client', side_effect=NotRunning(reason)), \
                mock.patch.object(tui.NotRunningApp, 'run') as run:
            self.assertEqual(tui.main(), 1)
        run.assert_called_once()


if __name__ == '__main__':
    unittest.main()
