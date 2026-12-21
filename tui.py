"""GPU Hunter's terminal interface: a client of daemon.py. It checks nothing
itself; the daemon does, whether or not anyone is looking.

    python tui.py              # attaches to the daemon; `q` leaves it running

Start the daemon first (`systemctl --user start gpuhunter`, see the README).
The keys are listed at the bottom of the screen.
"""
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time

from rich.text import Text
from textual.app import App, ComposeResult, SuspendNotSupported
from textual.binding import Binding
from textual.containers import Horizontal
from textual.message import Message
from textual.widgets import (Button, Checkbox, DataTable, Footer, Header, Label, RichLog, Select,
                             Static, TabbedContent, TabPane)

import monitor
from common import fmt_price
from ipc import Client, NotRunning

ALL_ITEMS = 'All items'
LOG_KEEP = 2000  # lines kept on the Log tab
# (key to sort by, title, width). Sized for the real data: retailer names run to
# 22 characters (marketplace.nvidia.com) and a timestamp is 19.
COLUMNS = {
    'dash': [('item', 'Item', 16), ('store', 'Store', 22), ('product', 'Product', 56),
             ('price', 'Price', 11), ('stock', 'Stock', 10), ('seen', 'Last seen', 20)],
    'alerts': [('time', 'Time', 19), ('reason', 'Alert', 28), ('item', 'Item', 14), ('store', 'Store', 22),
               ('product', 'Product', 42), ('price', 'Price', 11)],
    'stores': [('on', 'On', 3), ('store', 'Store', 12), ('every', 'Every', 10), ('status', 'Status', 60),
               ('matched', 'Matched', 9), ('checked', 'Last checked', 19)],
    'watchlist': [('on', 'On', 3), ('item', 'Item', 20), ('query', 'Search for', 24),
                  ('price', 'Target price', 13), ('retailers', 'Stores', 30)],
}
TAB_IDS = {'dashboard': 'tab_dashboard', 'alerts': 'tab_alerts', 'stores': 'tab_stores',
           'log': 'tab_log', 'settings': 'tab_settings'}


class Row:
    """One row of a table: its cells, a style for all of them, and a page to open."""

    def __init__(self, *values, style='', url=''):
        self.values, self.style, self.url = values, style, url


def status_text(status, job='', now=None):
    """The line at the top: what the daemon is doing (as the desktop app puts it)."""
    if status['running']:
        return f'Checking…  {job}' if job else 'Checking…'
    if status['paused']:
        return 'Paused - press Resume or Check now'
    due = status.get('next_run_at')
    if due:
        left = max(0, int(due - (now or time.time())))
        return f'Next check in {left // 60}:{left % 60:02d}'
    return 'Idle'


def dashboard_rows(state, item=ALL_ITEMS, in_stock_only=False, hide_stale=True):
    """Rows for the Dashboard and its summary line, as the desktop app shows them:
    by item, in stock first, cheapest first. The cheapest in stock of an item is
    yellow, in stock green, out grey; listings missing from their store's latest
    search are greyed out, or hidden with hide_stale."""
    listings = [l for l in state['listings'].values()
                if 'url' in l and (item == ALL_ITEMS or l['item'] == item)]
    if in_stock_only:
        listings = [l for l in listings if l['in_stock']]
    # A store skipped this check (not due, or blocked), which leaves its listings current.
    stale = {id(l) for l in listings if monitor.listing_is_stale(l, state)}
    best = {}
    for l in listings:
        if l['in_stock'] and l.get('price') is not None and id(l) not in stale:
            if l['item'] not in best or l['price'] < best[l['item']]['price']:
                best[l['item']] = l
    rows = []
    for l in sorted(listings, key=lambda x: (x['item'], not x['in_stock'], x.get('price') or 1e12)):
        if id(l) in stale and hide_stale:
            continue
        style = ('grey50' if id(l) in stale else 'bold yellow' if best.get(l['item']) is l
                 else 'green' if l['in_stock'] else 'grey58')
        rows.append(Row(l['item'], l['retailer'], l['name'], fmt_price(l.get('price')),
                        'In stock' if l['in_stock'] else 'Out', l['last_seen'], style=style, url=l['url']))
    if best:
        summary = 'Cheapest in stock:   ' + '     '.join(
            f"{name}: {fmt_price(l['price'])} at {l['retailer']}" for name, l in best.items())
    elif listings:
        summary = 'Nothing in stock right now.'
    else:
        summary = 'No results yet. Add an item to the watchlist (e edits config.json), then press c (Check now).'
    return rows, summary


def alert_rows(state):
    """The alert history, newest first."""
    return [Row(a['time'], a['reason'], a['item'], a['retailer'], a['name'], fmt_price(a.get('price')),
                url=a['url']) for a in reversed(state.get('alert_history', []))]


def store_rows(config, state):
    """One row per store - on or off, how often, how its latest checks went - and
    the store's own notes (by row number) to show under the table. ("x" for on:
    plain ASCII, since not every terminal font has a tick.)"""
    rows, notes = [], {}
    for r in config['retailers']:
        on = r.get('enabled', True)
        entries = {k: v for k, v in state['health'].items() if k.split(' / ')[0] == r['name']}
        matched = sum(v.get('last_matched', 0) or 0 for v in entries.values())
        unloaded = sum(v.get('last_unloaded', 0) or 0 for v in entries.values())
        failing = {k: v for k, v in entries.items() if v.get('failures')}
        if not on:
            status, style = 'Off', 'grey50'
        elif not entries:
            status, style = 'Not checked yet', ''
        elif failing:
            worst = max(failing.values(), key=lambda v: v['failures'])
            status, style = f"Problem x{worst['failures']}: {worst.get('last_error', '')}", 'red'
        elif unloaded and not matched:
            status, style = f'Partly blocked: {unloaded} results never loaded', 'red'
        elif unloaded:
            status, style = f'OK, but {unloaded} results never loaded', 'green'
        elif not matched:
            status, style = 'Page loads, but nothing matched your items', ''
        else:
            status, style = 'OK', 'green'
        last = max((v.get('last_checked', '') for v in entries.values()), default='')
        every = f"{r['interval_minutes']:g} min" if r.get('interval_minutes') else 'each check'
        notes[str(len(rows))] = r.get('_status', '')
        rows.append(Row('x' if on else '', r['name'], every, status, matched if entries else '', last,
                        style=style))
    return rows, notes


def watchlist_rows(config):
    rows = []
    for item in config['watchlist']:
        stores = ', '.join(item.get('retailers') or []) or 'all enabled stores'
        rows.append(Row('x' if item.get('enabled', True) else '', item.get('name', '?'), item.get('query', ''),
                        fmt_price(item.get('max_price')), stores))
    return rows


def settings_text(config, data_dir, history_file):
    """The settings, one "name  value" per line. The Discord webhook is only said
    to be set: it is a secret."""
    s = config['settings']
    start, end = s.get('quiet_start', ''), s.get('quiet_end', '')
    quiet = f'{start} to {end}' if start and end else 'off'
    lines = [
        ('Check every', f"{s.get('check_interval_minutes', 0) or 0:g} minutes"),
        ('Alert on a price drop of', f"{s.get('alert_drop_percent', 5):g}%"),
        ('Warn after', f"{s.get('health_alert_after', 3)} checks in a row with no results"),
        ('Discord webhook', 'set' if s.get('discord_webhook_url') else 'not set'),
        ('Quiet hours', quiet),
        ('Browser', s.get('browser', 'auto')),
        ('Start checking at launch', 'yes' if s.get('auto_start', True) else 'no'),
        ('Data folder', data_dir),
        ('Price history', history_file),
    ]
    text = Text()
    for name, value in lines:
        text.append(f'{name}  ', style='bold')
        text.append(str(value))
        text.append('\n')
    return text


def default_editor():
    """$EDITOR or $VISUAL if set, else the first of a few common editors that is
    installed, else '' ($EDITOR may carry flags: "code -w")."""
    return (os.environ.get('EDITOR') or os.environ.get('VISUAL')
            or next((e for e in ('nano', 'vim', 'vi') if shutil.which(e)), ''))


class FromDaemon(Message):
    """One message from the daemon, read on its own thread."""

    def __init__(self, message):
        super().__init__()
        self.message = message


class DaemonGone(Message):
    """The daemon closed the connection, or stopped."""

    def __init__(self, reason):
        super().__init__()
        self.reason = reason


class GpuHunterApp(App):
    """The screens, fed by the daemon: Dashboard, Alerts, Stores, Log, Watchlist & settings."""
    TITLE = 'GPU Hunter'
    CSS = """
    #top { height: 3; padding: 0 1; align: center middle; }
    #status { width: 1fr; content-align: center middle; color: $text-muted; }
    #top Button { margin-left: 1; }
    #tabs { height: 1fr; }
    TabPane { padding: 0 1; }
    #filters { height: auto; padding: 0 1; align: center middle; }
    #filters Select { width: 26; }
    #filters Checkbox { margin-left: 2; }
    #summary { height: auto; padding: 0 1; color: $success; }
    #store_note { height: auto; max-height: 7; padding: 0 1; color: $text-muted; }
    #settings { height: auto; padding: 0 1; }
    #link_bar { display: none; height: auto; padding: 0 1; background: $panel; }
    #link_bar.visible { display: block; }
    DataTable { height: 1fr; }
    """
    BINDINGS = [
        Binding('c', 'check_now', 'Check now'),
        Binding('p', 'toggle_pause', 'Pause/Resume'),
        Binding('s', 'stop_check', 'Stop check'),
        Binding('o', 'copy_link', 'Copy link'),
        Binding('e', 'edit_config', 'Edit config.json'),
        Binding('i', 'toggle_in_stock', 'In stock only'),
        Binding('h', 'toggle_stale', 'Show stale'),
        Binding('1', "tab('dashboard')", 'Dashboard', show=False),
        Binding('2', "tab('alerts')", 'Alerts', show=False),
        Binding('3', "tab('stores')", 'Stores', show=False),
        Binding('4', "tab('log')", 'Log', show=False),
        Binding('5', "tab('settings')", 'Watchlist', show=False),
        Binding('q', 'quit', 'Leave'),
    ]

    def __init__(self, client):
        super().__init__()
        self.client = client
        self.status = {'running': False, 'paused': False, 'next_run_at': None, 'interval_minutes': 0}
        self.state = {'listings': {}, 'health': {}, 'alert_history': []}
        self.config = None
        self.config_file = self.data_dir = self.history_file = None
        self.current_job = ''
        self._shown_status = None
        self.last_link = None                  # printed in the terminal when the screen is left
        self.toasts, self.shown_log = [], []      # what was shown, for the tests
        self.links = {'dash': {}, 'alerts': {}}   # table -> row key -> page it opens
        self.sorting = {}                         # table -> (column, descending)
        self.store_notes = {}
        self._pending_alerts = []                 # shown as pop-ups when the check ends

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id='top'):
            yield Label('Connecting to GPU Hunter…', id='status')
            yield Button('Check now', id='check', action='check_now')
            yield Button('Pause', id='pause', action='toggle_pause')
            yield Button('Stop', id='stop', action='stop_check', disabled=True)
        with TabbedContent(id='tabs'):
            with TabPane('Dashboard', id='tab_dashboard'):
                with Horizontal(id='filters'):
                    yield Select([], prompt=ALL_ITEMS, id='item')
                    yield Checkbox('In stock only', False, id='in_stock')
                    yield Checkbox('Hide listings missing from the last check', True, id='hide_stale')
                yield Label('', id='summary')
                yield DataTable(id='dash', cursor_type='row')
            with TabPane('Alerts', id='tab_alerts'):
                yield DataTable(id='alerts', cursor_type='row')
            with TabPane('Stores', id='tab_stores'):
                yield DataTable(id='stores', cursor_type='row')
                yield Static('', id='store_note')
            with TabPane('Log', id='tab_log'):
                yield RichLog(id='log', max_lines=LOG_KEEP, wrap=False)
            with TabPane('Watchlist & settings', id='tab_settings'):
                yield Static('', id='settings')
                yield DataTable(id='watchlist')
        yield Static('', id='link_bar')  # the last copied link, shown until the screen is left
        yield Footer()

    def on_mount(self):
        # The daemon's messages arrive on their own thread; each is posted to this one.
        threading.Thread(target=self._read, name='daemon', daemon=True).start()
        self.set_interval(1, self.refresh_header)

    def on_unmount(self):
        self.client.close()

    def _read(self):
        try:
            while True:
                message = self.client.recv()
                if message is not None:
                    self.post_message(FromDaemon(message))
        except (ConnectionError, OSError) as e:
            self.post_message(DaemonGone(str(e)))

    # ------------------------------------------------------------------ what the daemon says
    def on_from_daemon(self, event: FromDaemon):
        self.handle(event.message)

    def on_daemon_gone(self, event: DaemonGone):
        self.exit(f'GPU Hunter stopped, or stopped answering: {event.reason}', return_code=1)

    def handle(self, m):
        kind = m.get('type')
        if kind == 'hello':
            if m.get('error'):
                return self.exit(f"GPU Hunter could not answer: {m['error']}", return_code=1)
            self.status, self.state = m['status'], m['state']
            self.data_dir, self.history_file = m['data_dir'], m['history_file']
            self.config_file = m.get('config_file')
            for line in m['log']:
                self.show_log(line)
            self.refresh_data()
            self.refresh_header()
            self.client.send('get_config')
        elif kind == 'log':
            self.show_log(m)
            if m['text'].startswith('[*] ') and ' / ' in m['text']:
                self.current_job = m['text'][4:]  # "[*] newegg / RTX 5070 Ti"
                self.refresh_header()
        elif kind == 'status':
            self.status = {k: v for k, v in m.items() if k != 'type'}
            self.refresh_header()
        elif kind == 'pass_started':
            self.status['running'] = True
            self.current_job, self._pending_alerts = '', []
            self.refresh_header()
        elif kind == 'pass_done':
            self.status['running'] = False
            self.state = m['state']
            self.refresh_data()
            self.flush_alerts()
        elif kind == 'alert':
            self._pending_alerts.append(m)
        elif kind == 'error':  # a check that failed is over
            self.status['running'] = False
            self.refresh_header()
            self.toast(m['text'], title='Error', severity='error')
        elif kind == 'notice':
            self.toast(m['text'], title='Notice')
        elif kind == 'reply':
            if m.get('cmd') == 'get_config' and m.get('ok'):
                self.config = m['config']
                self.refresh_stores()
                self.refresh_settings()
                self.refresh_item_choices()
                self.refresh_dashboard()
            elif not m.get('ok'):
                self.toast(m.get('error') or 'not done', title='Not done', severity='error')

    def show_log(self, line):
        self.log_line(line['text'], line['ts'])

    def log_line(self, body, ts=None):
        style = ('green' if body.startswith(('[ALERT]', '✅')) else
                 'red' if body.startswith('[!]') else
                 'yellow' if body.startswith(('[NOTICE]', '⚠', '[?]', '[-]')) else '')
        text = f"{time.strftime('%H:%M:%S', time.localtime(ts or time.time()))}  {body}"
        self.shown_log.append(text)
        del self.shown_log[:-LOG_KEEP]
        self.query_one('#log', RichLog).write(Text(text, style=style))

    def toast(self, body, title='', severity='information'):
        self.toasts.append((title, body))
        self.notify(body, title=title or None, severity=severity, timeout=10, markup=False)

    def flush_alerts(self):
        """Pop-ups for this check's alerts: up to 3 on their own, else one summary
        (a first check with a target price can match dozens of listings)."""
        alerts, self._pending_alerts = self._pending_alerts, []
        if len(alerts) <= 3:
            for a in alerts:
                l = a['listing']
                self.toast(f"{l['name'][:80]}\n{fmt_price(l.get('price'))} at {l['retailer']}", title=a['reason'])
        elif alerts:
            priced = [a['listing'] for a in alerts if a['listing'].get('price') is not None]
            cheapest = min(priced, key=lambda l: l['price'], default=alerts[0]['listing'])
            self.toast(f"Cheapest: {fmt_price(cheapest['price'])} at {cheapest['retailer']}\n"
                       'The Alerts tab has them all.', title=f'{len(alerts)} new deals found')

    # ------------------------------------------------------------------ the screens
    def refresh_data(self):
        self.refresh_dashboard()
        self.fill('alerts', alert_rows(self.state))
        self.refresh_stores()

    def refresh_dashboard(self):
        chosen = self.query_one('#item', Select).value  # Select.NULL (not None) until an item is picked
        rows, summary = dashboard_rows(
            self.state, chosen if isinstance(chosen, str) else ALL_ITEMS,
            self.query_one('#in_stock', Checkbox).value, self.query_one('#hide_stale', Checkbox).value)
        # Text, not str, everywhere text is shown: a str would be read as markup, and
        # product names and store notes can hold "[...]".
        self.query_one('#summary', Label).update(Text(summary))
        self.fill('dash', rows)

    def refresh_stores(self):
        if self.config is not None:
            rows, self.store_notes = store_rows(self.config, self.state)
            self.fill('stores', rows)
            table = self.query_one('#stores', DataTable)
            self.query_one('#store_note', Static).update(Text(self.store_notes.get(str(table.cursor_row), '')))

    def refresh_settings(self):
        self.query_one('#settings', Static).update(settings_text(self.config, self.data_dir, self.history_file))
        self.fill('watchlist', watchlist_rows(self.config))

    def refresh_item_choices(self):
        """The Dashboard's item menu follows the watchlist, keeping the choice if it still exists."""
        select = self.query_one('#item', Select)
        chosen = select.value
        names = [i.get('name', '?') for i in self.config['watchlist']]
        select.set_options([(ALL_ITEMS, ALL_ITEMS)] + [(n, n) for n in names])
        if chosen in names:
            select.value = chosen

    def refresh_header(self):
        text = status_text(self.status, self.current_job)
        if text != self._shown_status:  # at most the countdown changes once a second: redraw only then
            self._shown_status = text
            self.query_one('#status', Label).update(Text(text))
        self.query_one('#pause', Button).label = 'Resume' if self.status['paused'] else 'Pause'
        self.query_one('#stop', Button).disabled = not self.status['running']

    def fill(self, table_id, rows):
        """Replace a table's contents. A row's key is its number; links[table][key]
        is the page it opens."""
        table = self.query_one(f'#{table_id}', DataTable)
        cursor = table.cursor_row
        table.clear(columns=True)
        for key, title, width in COLUMNS[table_id]:
            table.add_column(title, key=key, width=width)
        links = self.links[table_id] = {}
        for n, row in enumerate(rows):
            style = row.style + (f' link {row.url}' if row.url else '')
            table.add_row(*(Text(str(v), style=style) if style else str(v) for v in row.values), key=str(n))
            links[str(n)] = row.url
        if rows:
            table.move_cursor(row=min(cursor, len(rows) - 1))
        column, descending = self.sorting.get(table_id, (None, False))
        if column:
            self.sort_table(table_id, column, descending)

    def sort_table(self, table_id, column, descending):
        def key(value):
            text = value.plain if isinstance(value, Text) else str(value)
            if column == 'price':
                return float(text.replace('$', '').replace(',', '')) if '$' in text else float('inf')
            if column == 'matched':
                return float(text) if text.strip() else -1.0
            return text.lower()
        self.query_one(f'#{table_id}', DataTable).sort(column, key=key, reverse=descending)

    def on_data_table_header_selected(self, event: DataTable.HeaderSelected):
        """Clicking a column header sorts by it; clicking it again reverses the order."""
        table = event.data_table
        column = event.column_key.value
        if column not in {c[0] for c in COLUMNS.get(table.id, ())}:
            return
        previous, descending = self.sorting.get(table.id, (None, False))
        descending = not descending if previous == column else False
        self.sorting[table.id] = (column, descending)
        self.sort_table(table.id, column, descending)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted):
        if event.data_table.id == 'stores':  # the store's own notes, under the table
            self.query_one('#store_note', Static).update(Text(self.store_notes.get(event.row_key.value, '')))

    def on_checkbox_changed(self, event: Checkbox.Changed):
        if event.checkbox.id in ('in_stock', 'hide_stale'):
            self.refresh_dashboard()

    def on_select_changed(self, event: Select.Changed):
        if event.select.id == 'item':
            self.refresh_dashboard()

    # ------------------------------------------------------------------ keys
    def action_check_now(self):
        self.client.send('check_now')

    def action_toggle_pause(self):
        self.client.send('resume' if self.status['paused'] else 'pause')

    def action_stop_check(self):
        self.client.send('stop')

    def action_toggle_in_stock(self):
        self.query_one('#in_stock', Checkbox).value = not self.query_one('#in_stock', Checkbox).value

    def action_toggle_stale(self):
        """Show or hide listings that were missing from their store's latest search."""
        self.query_one('#hide_stale', Checkbox).value = not self.query_one('#hide_stale', Checkbox).value

    def action_tab(self, tab: str):
        self.query_one(TabbedContent).active = TAB_IDS[tab]

    def selected_url(self):
        """The page of the selected row: of the table in focus, else of the active tab's."""
        table = self.focused
        if not (isinstance(table, DataTable) and table.id in self.links):
            table_id = {'tab_dashboard': 'dash', 'tab_alerts': 'alerts'}.get(self.query_one(TabbedContent).active)
            table = self.query_one(f'#{table_id}', DataTable) if table_id else None
        if table is not None and table.row_count:
            row_key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
            return self.links[table.id].get(row_key)

    def action_copy_link(self):
        """The selected row's page onto the clipboard of the machine the terminal runs
        on. This asks the terminal itself (OSC 52), so it works over SSH with nothing
        installed on the server - in most terminals. The link is shown as well, for
        the others, printed once more on leaving, and product names are links a
        terminal may open on a click."""
        url = self.selected_url()
        if url:
            self.last_link = url
            self.copy_to_clipboard(url)
            bar = self.query_one('#link_bar', Static)
            bar.update(Text.assemble(('Link', 'bold'), '\n', url, '\n',   # the link alone on its line, to select
                                     ('Copied to the clipboard of the machine your terminal runs on, where the '
                                      'terminal can do that (macOS Terminal and mosh cannot: select the line above '
                                      'instead). Clicking a product name opens its page where the terminal opens '
                                      'links.', 'grey58')))
            bar.add_class('visible')
            self.log_line(f'Link: {url}')

    def action_quit(self):
        self.exit(self.last_link)  # main() prints it in the plain terminal, after the screen is gone

    def action_edit_config(self):
        """config.json in $EDITOR, the screen set aside meanwhile; then tell the daemon."""
        editor = default_editor()
        if not self.config_file:
            return self.toast('Still waiting for GPU Hunter to answer.', severity='error')
        if not editor:
            return self.toast('Set $EDITOR to your editor, then press e again.', severity='error')
        command = [*shlex.split(editor), self.config_file]
        try:
            with self.suspend():
                saved = subprocess.call(command) == 0
        except SuspendNotSupported:  # no terminal to set aside (a headless run)
            saved = subprocess.call(command) == 0
        if saved:
            self.client.send('reschedule')  # a new interval applies now
            self.client.send('get_config')
            self.toast('Saved: a new check interval applies now, everything else from the next check on'
                       ' (c checks now).', title='config.json')


class NotRunningApp(App):
    """What you see when no daemon is running: why, and how to start one."""
    TITLE = 'GPU Hunter'
    CSS = "#why { padding: 1 2; }"
    BINDINGS = [Binding('q', 'quit', 'Leave')]

    def __init__(self, reason):
        super().__init__()
        self.reason = reason

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(f"{self.reason}\n\nStart the daemon first, then run this again:\n\n"
                     "    systemctl --user start gpuhunter\n\n"
                     '(The README\'s "Run in the background" section has the set-up.)', id='why')
        yield Footer()


def main():
    try:
        client = Client()
    except NotRunning as e:
        NotRunningApp(str(e)).run()
        return 1
    app = GpuHunterApp(client)
    app.run()
    if app.return_value:
        # The last link copied with `o`, printed with a plain print now that the screen
        # is gone: nothing wraps it here, so a long one is wrapped by the terminal
        # itself and selects as one unbroken line.
        print(f'Link: {app.return_value}', flush=True)
    return app.return_code


if __name__ == '__main__':
    sys.exit(main())
