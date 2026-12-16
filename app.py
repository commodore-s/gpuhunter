"""GPU Hunter desktop app (CustomTkinter).

Run:   python app.py
Data:  %APPDATA%\\GPUHunter  (config.json, state.json, price_history.csv)

The scraping engine (monitor.run_once) runs on a background thread; it talks to
the UI only through a queue, which the UI polls - Tk is not thread-safe.
"""
import ctypes
import json
import os
import queue
import random
import sys
import threading
import time
import tkinter as tk
import traceback
import webbrowser
from pathlib import Path
from tkinter import messagebox, ttk

import customtkinter as ctk

import monitor
import scrapers
import storage
from alerts import Notifier
from common import Listing, add_log_sink

APP_NAME = 'GPU Hunter'
LOG_MAX_LINES = 4000
STORE_TEMPLATE = {
    'name': 'newstore',
    'enabled': False,
    'search_url': 'https://www.example.com/search?q={query}',
    'item_selector': '.product-card',
    'name_selector': 'a.product-title',
    'link_selector': 'a.product-title',
    'result_price_selector': '.price',
    'in_stock_text': ['add to cart'],
    'availability_text': ['sold out', 'out of stock'],
}


def app_data_dir():
    # GPUHUNTER_DATA overrides (testing, or a portable install on a USB stick).
    override = os.environ.get('GPUHUNTER_DATA')
    if override:
        return Path(override)
    return Path(os.environ.get('APPDATA') or Path.home()) / 'GPUHunter'


def fmt_price(p):
    return f"${p:,.2f}" if isinstance(p, (int, float)) else '—'


def split_list(text):
    return [t.strip() for t in text.replace('\n', ',').split(',') if t.strip()]


# ============================================================================ log file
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


# ============================================================================ worker
class Worker:
    """Runs checks on a background thread: on schedule, or when asked."""

    def __init__(self, events):
        self.events = events
        self._wake = threading.Event()
        self._quit = threading.Event()
        self._abort = False
        self._force = False
        self.paused = False
        self.running = False
        self.next_run_at = None
        self.thread = threading.Thread(target=self._loop, name='checker', daemon=True)

    def start(self, auto_start):
        self.paused = not auto_start
        if auto_start:
            self.next_run_at = time.time() + 2  # first check right after launch
        self.thread.start()

    def check_now(self):
        self._force = True
        self._wake.set()

    def set_paused(self, paused):
        self.paused = paused
        if not paused and self.next_run_at is None:
            self.next_run_at = time.time() + 2
        self._wake.set()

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
        # Jitter so requests don't land at the exact same second every cycle.
        self.next_run_at = time.time() + minutes * 60 * random.uniform(0.85, 1.15) if minutes > 0 else None

    def _loop(self):
        while not self._quit.is_set():
            due = (not self.paused and self.next_run_at is not None and time.time() >= self.next_run_at)
            if self._force or due:
                self._force = False
                self._run_pass()
            self._wake.wait(timeout=1.0)
            self._wake.clear()

    def _run_pass(self):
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
                                       should_stop=lambda: self._abort or self._quit.is_set())
            self.events.put(('pass_done', {'state': state, 'count': len(summary['listings']),
                                           'alerts': len(summary['alerts']),
                                           'stopped': summary['stopped']}))
        except Exception as e:
            LogFile.write(traceback.format_exc())
            self.events.put(('error', f"{type(e).__name__}: {e}"))
        finally:
            self.running = False
            self._schedule(settings)


# ============================================================================ helpers
class Table(ctk.CTkFrame):
    """ttk.Treeview with a scrollbar, click-to-sort headers and row actions."""

    def __init__(self, master, columns, widths, on_open=None, height=12):
        super().__init__(master, fg_color='transparent')
        self.columns = columns
        self.tree = ttk.Treeview(self, columns=columns, show='headings', height=height,
                                 selectmode='browse')
        for col, w in zip(columns, widths):
            self.tree.heading(col, text=col, command=lambda c=col: self.sort_by(c))
            self.tree.column(col, width=w, minwidth=40, stretch=(w >= 250),
                             anchor='e' if col in ('Price', 'Matched') else 'w')
        bar = ctk.CTkScrollbar(self, command=self.tree.yview)
        self.tree.configure(yscrollcommand=bar.set)
        self.tree.pack(side='left', fill='both', expand=True)
        bar.pack(side='right', fill='y')
        self.rows = []          # list of (values, tags, payload)
        self.payload = {}       # iid -> payload
        self.sort_col, self.sort_rev = None, False
        if on_open:
            self.tree.bind('<Double-1>', lambda e: self._open(on_open))
            self.tree.bind('<Return>', lambda e: self._open(on_open))
        for tag, color in (('instock', '#4ade80'), ('out', '#9ca3af'), ('best', '#facc15'),
                           ('stale', '#6b7280'), ('bad', '#f87171'), ('ok', '#4ade80'),
                           ('off', '#6b7280')):
            self.tree.tag_configure(tag, foreground=color)

    def set_rows(self, rows):
        self.rows = rows
        self._render()

    def sort_by(self, col):
        self.sort_rev = (not self.sort_rev) if self.sort_col == col else False
        self.sort_col = col
        self._render()

    def _render(self):
        rows = list(self.rows)
        if self.sort_col:
            i = self.columns.index(self.sort_col)

            def key(r):
                v = r[0][i]
                if isinstance(v, str) and v.startswith('$'):
                    try:
                        return (0, float(v[1:].replace(',', '')))
                    except ValueError:
                        pass
                return (1, str(v).lower())
            rows.sort(key=key, reverse=self.sort_rev)
        selected = self.selected()
        self.tree.delete(*self.tree.get_children())
        self.payload = {}
        for values, tags, payload in rows:
            iid = self.tree.insert('', 'end', values=values, tags=tags)
            self.payload[iid] = payload
            if payload is not None and payload == selected:
                self.tree.selection_set(iid)

    def selected(self):
        sel = self.tree.selection()
        return self.payload.get(sel[0]) if sel else None

    def _open(self, fn):
        p = self.selected()
        if p is not None:
            fn(p)


def labeled(master, text, row, widget, hint=None):
    ctk.CTkLabel(master, text=text, anchor='w').grid(row=row, column=0, sticky='w', padx=(0, 12), pady=5)
    widget.grid(row=row, column=1, sticky='ew', pady=5)
    if hint:
        ctk.CTkLabel(master, text=hint, anchor='w', text_color='gray60',
                     font=ctk.CTkFont(size=11)).grid(row=row, column=2, sticky='w', padx=10)
    return widget


ICON_FILE = storage.BASE_DIR / 'assets' / 'icon.ico'


def set_icon(window):
    """Title-bar/taskbar icon. CTkToplevel swaps in CustomTkinter's own icon ~200 ms
    after opening, so pop-up windows get ours again just after that."""
    if not ICON_FILE.exists():
        return
    window.iconbitmap(str(ICON_FILE))
    if isinstance(window, ctk.CTkToplevel):
        window.after(300, lambda: window.winfo_exists() and window.iconbitmap(str(ICON_FILE)))


# ============================================================================ app
class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title(APP_NAME)
        set_icon(self)
        self.geometry('1180x740')
        self.minsize(980, 600)
        self.events = queue.Queue()
        self.data_dir = storage.set_data_dir(app_data_dir())
        LogFile.open(Path(self.data_dir) / 'gpuhunter.log')
        add_log_sink(LogFile.write)
        add_log_sink(lambda m: self.events.put(('log', m)))
        try:
            storage.sync_store_defaults()  # store fixes shipped in this version
        except (storage.ConfigError, OSError) as e:
            LogFile.write(f'[!] Could not update store settings: {e}')
        self.config_data = self._load_config_or_die()
        self.app_state = storage.load_state()
        self.current_job = ''
        self.selected_item = None   # index into watchlist being edited (None = new)
        self._toasts = []
        self._pending_alerts = []

        s = self.config_data['settings']
        ctk.set_appearance_mode(s.get('theme', 'dark'))
        self._style_tables()
        self._build_header()
        self.tabs = ctk.CTkTabview(self)
        self.tabs.pack(fill='both', expand=True, padx=12, pady=(0, 12))
        for name in ('Dashboard', 'Watchlist', 'Stores', 'Alerts', 'Log', 'Settings'):
            self.tabs.add(name)
        self._build_dashboard(self.tabs.tab('Dashboard'))
        self._build_watchlist(self.tabs.tab('Watchlist'))
        self._build_stores(self.tabs.tab('Stores'))
        self._build_alerts(self.tabs.tab('Alerts'))
        self._build_log(self.tabs.tab('Log'))
        self._build_settings(self.tabs.tab('Settings'))
        self.refresh_all()
        first = self.wl_table.tree.get_children()
        if first:  # open the watchlist editor on the first item
            self.wl_table.tree.selection_set(first[0])

        self.worker = Worker(self.events)
        self.worker.start(auto_start=s.get('auto_start', True))
        self.protocol('WM_DELETE_WINDOW', self.on_close)
        self.after(150, self._poll_events)
        self.after(1000, self._tick)

    # ----------------------------------------------------------------- setup
    def _load_config_or_die(self):
        try:
            return storage.load_config()
        except storage.ConfigError as e:
            messagebox.showerror(APP_NAME, f"Could not read the settings file:\n\n{e}\n\n"
                                           f"Fix or delete it and restart.")
            os.startfile(self.data_dir) if hasattr(os, 'startfile') else None
            sys.exit(1)

    def _style_tables(self):
        dark = ctk.get_appearance_mode() == 'Dark'
        bg, fg, head = ('#242424', '#e5e7eb', '#333333') if dark else ('#ffffff', '#111827', '#e5e7eb')
        style = ttk.Style(self)
        style.theme_use('clam')
        style.configure('Treeview', background=bg, fieldbackground=bg, foreground=fg,
                        rowheight=26, borderwidth=0, font=('Segoe UI', 10))
        style.configure('Treeview.Heading', background=head, foreground=fg, relief='flat',
                        font=('Segoe UI', 10, 'bold'))
        style.map('Treeview', background=[('selected', '#1f6aa5')], foreground=[('selected', '#ffffff')])
        style.map('Treeview.Heading', background=[('active', head)])

    def _build_header(self):
        bar = ctk.CTkFrame(self, fg_color='transparent')
        bar.pack(fill='x', padx=16, pady=(12, 4))
        ctk.CTkLabel(bar, text=APP_NAME, font=ctk.CTkFont(size=22, weight='bold')).pack(side='left')
        self.status = ctk.CTkLabel(bar, text='Starting…', text_color='gray70')
        self.status.pack(side='left', padx=20)
        self.btn_stop = ctk.CTkButton(bar, text='Stop', width=80, fg_color='#7f1d1d',
                                      hover_color='#991b1b', command=self.stop_check, state='disabled')
        self.btn_stop.pack(side='right', padx=(6, 0))
        self.btn_pause = ctk.CTkButton(bar, text='Pause', width=90, command=self.toggle_pause)
        self.btn_pause.pack(side='right', padx=(6, 0))
        self.btn_check = ctk.CTkButton(bar, text='Check now', width=110, command=self.check_now)
        self.btn_check.pack(side='right')

    # ----------------------------------------------------------------- dashboard
    def _build_dashboard(self, tab):
        top = ctk.CTkFrame(tab, fg_color='transparent')
        top.pack(fill='x', pady=(4, 8))
        ctk.CTkLabel(top, text='Item').pack(side='left')
        self.dash_item = ctk.CTkOptionMenu(top, values=['All items'], width=200,
                                           command=lambda _: self.refresh_dashboard())
        self.dash_item.pack(side='left', padx=(6, 16))
        self.dash_instock = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(top, text='In stock only', variable=self.dash_instock,
                        command=self.refresh_dashboard).pack(side='left')
        self.dash_hide_stale = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(top, text='Hide listings missing from the last check',
                        variable=self.dash_hide_stale, command=self.refresh_dashboard).pack(side='left', padx=16)
        self.dash_summary = ctk.CTkLabel(tab, text='', anchor='w', justify='left',
                                         font=ctk.CTkFont(size=14, weight='bold'))
        self.dash_summary.pack(fill='x', pady=(0, 8))
        self.dash_table = Table(tab, ['Item', 'Store', 'Product', 'Price', 'Stock', 'Last seen'],
                                [140, 130, 470, 100, 80, 150], on_open=webbrowser.open, height=18)
        self.dash_table.pack(fill='both', expand=True)
        ctk.CTkLabel(tab, text='Double-click a row to open the product page. Click a column header to sort. '
                               'Yellow = cheapest in stock for that item.',
                     text_color='gray60', anchor='w').pack(fill='x', pady=(6, 0))

    def refresh_dashboard(self):
        names = [i['name'] for i in self.config_data['watchlist']]
        self.dash_item.configure(values=['All items'] + names)
        if self.dash_item.get() not in ['All items'] + names:
            self.dash_item.set('All items')
        chosen = self.dash_item.get()
        last_pass = self.app_state.get('last_pass')
        listings = [l for l in self.app_state['listings'].values() if 'url' in l]
        listings = [l for l in listings if chosen == 'All items' or l['item'] == chosen]
        if self.dash_instock.get():
            listings = [l for l in listings if l['in_stock']]
        if self.dash_hide_stale.get() and last_pass:
            listings = [l for l in listings if l['last_seen'] >= last_pass]

        best = {}
        for l in listings:
            if l['in_stock'] and l.get('price') is not None and (not last_pass or l['last_seen'] >= last_pass):
                if l['item'] not in best or l['price'] < best[l['item']]['price']:
                    best[l['item']] = l
        rows = []
        for l in sorted(listings, key=lambda x: (x['item'], not x['in_stock'], x.get('price') or 1e12)):
            stale = bool(last_pass and l['last_seen'] < last_pass)
            tag = 'stale' if stale else ('best' if best.get(l['item']) is l else
                                         'instock' if l['in_stock'] else 'out')
            rows.append(((l['item'], l['retailer'], l['name'], fmt_price(l.get('price')),
                          'In stock' if l['in_stock'] else 'Out', l['last_seen']), (tag,), l['url']))
        self.dash_table.set_rows(rows)
        if best:
            self.dash_summary.configure(text='Cheapest in stock:   ' + '     '.join(
                f"{k}: {fmt_price(v['price'])} at {v['retailer']}" for k, v in best.items()))
        elif listings:
            self.dash_summary.configure(text='Nothing in stock right now.')
        else:
            self.dash_summary.configure(text='No results yet. Add items on the Watchlist tab, then press "Check now".')

    # ----------------------------------------------------------------- watchlist
    def _build_watchlist(self, tab):
        tab.grid_columnconfigure(1, weight=1)
        tab.grid_rowconfigure(0, weight=1)
        left = ctk.CTkFrame(tab, fg_color='transparent')
        left.grid(row=0, column=0, sticky='nsw', padx=(0, 16))
        self.wl_table = Table(left, ['Item', 'Max price', 'On'], [180, 90, 40], height=16)
        self.wl_table.pack(fill='both', expand=True)
        self.wl_table.tree.bind('<<TreeviewSelect>>', lambda e: self._wl_load_selected())
        btns = ctk.CTkFrame(left, fg_color='transparent')
        btns.pack(fill='x', pady=(8, 0))
        ctk.CTkButton(btns, text='+ New item', width=110, command=self._wl_new).pack(side='left')
        ctk.CTkButton(btns, text='Delete', width=80, fg_color='#7f1d1d', hover_color='#991b1b',
                      command=self._wl_delete).pack(side='left', padx=8)

        form = ctk.CTkScrollableFrame(tab, label_text='Item details')
        form.grid(row=0, column=1, sticky='nsew')
        form.grid_columnconfigure(1, weight=1)
        self.wl_enabled = tk.BooleanVar(value=True)
        labeled(form, 'Watching', 0, ctk.CTkCheckBox(form, text='Enabled', variable=self.wl_enabled))
        self.wl_name = labeled(form, 'Name', 1, ctk.CTkEntry(form), 'Shown in alerts, e.g. "RTX 5070 Ti"')
        self.wl_query = labeled(form, 'Search for', 2, ctk.CTkEntry(form), 'What to type into each store\'s search')
        self.wl_include = labeled(form, 'Must contain', 3, ctk.CTkEntry(form),
                                  'Comma-separated; ALL must appear in the title')
        self.wl_exclude = labeled(form, 'Skip if contains', 4, ctk.CTkEntry(form),
                                  'Comma-separated; e.g. laptop, desktop, cable')
        self.wl_max_price = labeled(form, 'Target price ($)', 5, ctk.CTkEntry(form),
                                    'Alert when in stock at or below. Blank = no target')
        self.wl_max_items = labeled(form, 'Results per store', 6, ctk.CTkEntry(form), 'Default 10')
        ctk.CTkLabel(form, text='Stores', anchor='w').grid(row=7, column=0, sticky='nw', pady=5)
        self.wl_stores_frame = ctk.CTkFrame(form, fg_color='transparent')
        self.wl_stores_frame.grid(row=7, column=1, columnspan=2, sticky='w', pady=5)
        self.wl_store_vars = {}
        ctk.CTkLabel(form, text='Store pages', anchor='w').grid(row=8, column=0, sticky='nw', pady=5)
        self.wl_urls = ctk.CTkTextbox(form, height=80)
        self.wl_urls.grid(row=8, column=1, sticky='ew', pady=5)
        ctk.CTkLabel(form, text='One per line: store = URL\nFor stores without a\nworking search (e.g. msi)',
                     anchor='w', justify='left', text_color='gray60',
                     font=ctk.CTkFont(size=11)).grid(row=8, column=2, sticky='nw', padx=10)
        ctk.CTkButton(form, text='Save item', command=self._wl_save).grid(row=9, column=1, sticky='w', pady=12)

    def _wl_build_store_checks(self):
        for w in self.wl_store_vars.values():
            w[1].destroy()
        self.wl_store_vars = {}
        names = [r['name'] for r in self.config_data['retailers']]
        self.wl_all_stores = tk.BooleanVar(value=True)
        if hasattr(self, '_wl_all_cb'):
            self._wl_all_cb.destroy()
        self._wl_all_cb = ctk.CTkCheckBox(self.wl_stores_frame, text='All enabled stores',
                                          variable=self.wl_all_stores, command=self._wl_toggle_all)
        self._wl_all_cb.grid(row=0, column=0, columnspan=4, sticky='w', pady=(0, 4))
        for i, name in enumerate(names):
            var = tk.BooleanVar(value=True)
            cb = ctk.CTkCheckBox(self.wl_stores_frame, text=name, variable=var, width=110)
            cb.grid(row=1 + i // 4, column=i % 4, sticky='w', pady=2)
            self.wl_store_vars[name] = (var, cb)
        self._wl_toggle_all()

    def _wl_toggle_all(self):
        state = 'disabled' if self.wl_all_stores.get() else 'normal'
        for var, cb in self.wl_store_vars.values():
            cb.configure(state=state)

    def refresh_watchlist(self):
        rows = []
        for i, it in enumerate(self.config_data['watchlist']):
            on = it.get('enabled', True)
            rows.append(((it.get('name', '?'), fmt_price(it.get('max_price')), '✓' if on else ''),
                         () if on else ('off',), i))
        self.wl_table.set_rows(rows)
        self._wl_build_store_checks()

    def _wl_set_entry(self, entry, value):
        entry.delete(0, 'end')
        if value not in (None, ''):
            entry.insert(0, str(value))

    def _wl_load_selected(self):
        idx = self.wl_table.selected()
        if idx is None:
            return
        self.selected_item = idx
        it = self.config_data['watchlist'][idx]
        self.wl_enabled.set(it.get('enabled', True))
        self._wl_set_entry(self.wl_name, it.get('name'))
        self._wl_set_entry(self.wl_query, it.get('query'))
        self._wl_set_entry(self.wl_include, ', '.join(it.get('include', [])))
        self._wl_set_entry(self.wl_exclude, ', '.join(it.get('exclude', [])))
        self._wl_set_entry(self.wl_max_price, it.get('max_price'))
        self._wl_set_entry(self.wl_max_items, it.get('max_items'))
        only = it.get('retailers')
        self.wl_all_stores.set(not only)
        for name, (var, _) in self.wl_store_vars.items():
            var.set(not only or name in only)
        self._wl_toggle_all()
        self.wl_urls.delete('1.0', 'end')
        self.wl_urls.insert('1.0', '\n'.join(f"{k} = {v}" for k, v in (it.get('urls') or {}).items()))

    def _wl_new(self):
        self.selected_item = None
        self.wl_table.tree.selection_remove(self.wl_table.tree.selection())
        self.wl_enabled.set(True)
        for e in (self.wl_name, self.wl_query, self.wl_include, self.wl_exclude,
                  self.wl_max_price, self.wl_max_items):
            e.delete(0, 'end')
        self.wl_all_stores.set(True)
        self._wl_toggle_all()
        self.wl_urls.delete('1.0', 'end')
        self.wl_name.focus_set()

    def _wl_save(self):
        name = self.wl_name.get().strip()
        query = self.wl_query.get().strip()
        if not name:
            return messagebox.showwarning(APP_NAME, 'Give the item a name.')
        urls = {}
        for line in self.wl_urls.get('1.0', 'end').splitlines():
            if '=' in line:
                k, v = line.split('=', 1)
                if k.strip() and v.strip():
                    urls[k.strip()] = v.strip()
        if not query and not urls:
            return messagebox.showwarning(APP_NAME, 'Enter what to search for.')
        try:
            max_price = float(self.wl_max_price.get().replace('$', '').replace(',', '')) \
                if self.wl_max_price.get().strip() else None
            max_items = int(self.wl_max_items.get()) if self.wl_max_items.get().strip() else None
        except ValueError:
            return messagebox.showwarning(APP_NAME, 'Target price and results per store must be numbers.')

        cfg = storage.load_config()
        wl = cfg['watchlist']
        if any(i.get('name') == name for n, i in enumerate(wl) if n != self.selected_item):
            return messagebox.showwarning(APP_NAME, f'An item called "{name}" already exists.')
        item = dict(wl[self.selected_item]) if self.selected_item is not None else {}
        item.update(enabled=self.wl_enabled.get(), name=name, query=query,
                    include=split_list(self.wl_include.get()),
                    exclude=split_list(self.wl_exclude.get()), max_price=max_price)
        for key, value in (('max_items', max_items), ('urls', urls or None)):
            if value is None:
                item.pop(key, None)
            else:
                item[key] = value
        if self.wl_all_stores.get():
            item.pop('retailers', None)
        else:
            item['retailers'] = [n for n, (v, _) in self.wl_store_vars.items() if v.get()]
        if self.selected_item is None:
            wl.append(item)
            self.selected_item = len(wl) - 1
        else:
            wl[self.selected_item] = item
        self._save_config(cfg, f'Saved "{name}".')

    def _wl_delete(self):
        idx = self.wl_table.selected()
        if idx is None:
            return
        cfg = storage.load_config()
        name = cfg['watchlist'][idx].get('name')
        if messagebox.askyesno(APP_NAME, f'Delete "{name}" from the watchlist?'):
            del cfg['watchlist'][idx]
            self.selected_item = None
            self._save_config(cfg, f'Deleted "{name}".')
            self._wl_new()

    # ----------------------------------------------------------------- stores
    def _build_stores(self, tab):
        self.st_table = Table(tab, ['On', 'Store', 'Status', 'Matched', 'Last checked', 'Notes'],
                              [40, 110, 260, 70, 150, 420], on_open=lambda i: self._st_edit(i), height=14)
        self.st_table.pack(fill='both', expand=True)
        btns = ctk.CTkFrame(tab, fg_color='transparent')
        btns.pack(fill='x', pady=(8, 0))
        ctk.CTkButton(btns, text='Turn on / off', width=120, command=self._st_toggle).pack(side='left')
        ctk.CTkButton(btns, text='Edit settings…', width=120,
                      command=lambda: self._st_edit(self.st_table.selected())).pack(side='left', padx=8)
        ctk.CTkButton(btns, text='+ Add store…', width=120, command=lambda: self._st_edit(None)).pack(side='left')
        ctk.CTkButton(btns, text='Delete', width=80, fg_color='#7f1d1d', hover_color='#991b1b',
                      command=self._st_delete).pack(side='left', padx=8)
        ctk.CTkLabel(tab, text='Status covers the last check of each store. A store that keeps returning '
                               'nothing usually changed its page layout or is blocking automated browsers.',
                     text_color='gray60', anchor='w', wraplength=1000, justify='left').pack(fill='x', pady=(8, 0))

    def refresh_stores(self):
        rows = []
        for i, r in enumerate(self.config_data['retailers']):
            on = r.get('enabled', True)
            entries = {k: v for k, v in self.app_state['health'].items() if k.split(' / ')[0] == r['name']}
            if not on:
                status, tag = 'Off', 'off'
            elif not entries:
                status, tag = 'Not checked yet', ''
            else:
                failing = {k: v for k, v in entries.items() if v.get('failures')}
                matched = sum(v.get('last_matched', 0) or 0 for v in entries.values())
                unloaded = sum(v.get('last_unloaded', 0) or 0 for v in entries.values())
                if failing:
                    worst = max(failing.values(), key=lambda v: v['failures'])
                    status, tag = f"Problem x{worst['failures']}: {worst.get('last_error', '')}", 'bad'
                elif unloaded and not matched:
                    status, tag = f'Partly blocked: {unloaded} results never loaded', 'bad'
                elif unloaded:
                    status, tag = f'OK, but {unloaded} results never loaded', 'ok'
                elif not matched:
                    status, tag = 'Page loads, but nothing matched your items', ''
                else:
                    status, tag = 'OK', 'ok'
            last = max((v.get('last_checked', '') for v in entries.values()), default='')
            count = sum(v.get('last_matched', 0) or 0 for v in entries.values()) if entries else ''
            note = r.get('_status', '')
            rows.append((('✓' if on else '', r['name'], status, count, last, note), (tag,) if tag else (), i))
        self.st_table.set_rows(rows)

    def _st_toggle(self):
        idx = self.st_table.selected()
        if idx is None:
            return
        cfg = storage.load_config()
        r = cfg['retailers'][idx]
        r['enabled'] = not r.get('enabled', True)
        self._save_config(cfg, f"{r['name']} turned {'on' if r['enabled'] else 'off'}.")

    def _st_delete(self):
        idx = self.st_table.selected()
        if idx is None:
            return
        cfg = storage.load_config()
        name = cfg['retailers'][idx]['name']
        if messagebox.askyesno(APP_NAME, f'Delete the store "{name}"? Its settings will be lost.'):
            del cfg['retailers'][idx]
            self._save_config(cfg, f'Deleted store "{name}".')

    def _st_edit(self, idx):
        cfg = storage.load_config()
        data = cfg['retailers'][idx] if idx is not None else STORE_TEMPLATE
        win = ctk.CTkToplevel(self)
        set_icon(win)
        win.title(f"Store settings - {data.get('name')}" if idx is not None else 'New store')
        win.geometry('760x560')
        win.transient(self)
        win.grab_set()
        ctk.CTkLabel(win, text=('Advanced: CSS selectors and phrases this store is read with. '
                                '{query} in search_url is replaced by the item\'s search text.'),
                     wraplength=720, justify='left', anchor='w').pack(fill='x', padx=14, pady=(12, 6))
        box = ctk.CTkTextbox(win, font=ctk.CTkFont(family='Consolas', size=12))
        box.pack(fill='both', expand=True, padx=14)
        box.insert('1.0', json.dumps(data, indent=4, ensure_ascii=False))

        def save():
            try:
                new = json.loads(box.get('1.0', 'end'))
                assert isinstance(new, dict) and new.get('name'), 'needs a "name"'
                missing = monitor.validate_retailer(new)
                assert not missing, 'missing ' + ', '.join(missing)
            except (ValueError, AssertionError) as e:
                return messagebox.showerror(APP_NAME, f'Not saved: {e}', parent=win)
            fresh = storage.load_config()
            others = [r['name'] for n, r in enumerate(fresh['retailers']) if n != idx]
            if new['name'] in others:
                return messagebox.showerror(APP_NAME, f'A store named "{new["name"]}" already exists.', parent=win)
            if idx is None:
                fresh['retailers'].append(new)
            else:
                fresh['retailers'][idx] = new
            self._save_config(fresh, f"Saved store \"{new['name']}\".")
            win.destroy()

        row = ctk.CTkFrame(win, fg_color='transparent')
        row.pack(fill='x', padx=14, pady=12)
        ctk.CTkButton(row, text='Save', command=save).pack(side='right')
        ctk.CTkButton(row, text='Cancel', fg_color='gray30', command=win.destroy).pack(side='right', padx=8)

    # ----------------------------------------------------------------- alerts
    def _build_alerts(self, tab):
        self.al_table = Table(tab, ['Time', 'Alert', 'Item', 'Store', 'Product', 'Price'],
                              [150, 280, 120, 120, 360, 90], on_open=webbrowser.open, height=18)
        self.al_table.pack(fill='both', expand=True)
        row = ctk.CTkFrame(tab, fg_color='transparent')
        row.pack(fill='x', pady=(8, 0))
        ctk.CTkLabel(row, text='Double-click to open the product.', text_color='gray60').pack(side='left')
        ctk.CTkButton(row, text='Clear history', width=120, fg_color='gray30',
                      command=self._al_clear).pack(side='right')

    def refresh_alerts(self):
        rows = [((a['time'], a['reason'], a['item'], a['retailer'], a['name'], fmt_price(a.get('price'))),
                 (), a['url']) for a in reversed(self.app_state.get('alert_history', []))]
        self.al_table.set_rows(rows)

    def _al_clear(self):
        if self.worker.running:
            return messagebox.showinfo(APP_NAME, 'Wait for the current check to finish.')
        if messagebox.askyesno(APP_NAME, 'Clear the alert history?'):
            state = storage.load_state()
            state['alert_history'] = []
            storage.save_state(state)
            self.app_state = state
            self.refresh_alerts()

    # ----------------------------------------------------------------- log
    def _build_log(self, tab):
        self.log_box = ctk.CTkTextbox(tab, font=ctk.CTkFont(family='Consolas', size=12), wrap='none')
        self.log_box.pack(fill='both', expand=True)
        self.log_box.configure(state='disabled')
        row = ctk.CTkFrame(tab, fg_color='transparent')
        row.pack(fill='x', pady=(8, 0))
        ctk.CTkButton(row, text='Open data folder', width=140,
                      command=lambda: os.startfile(self.data_dir)).pack(side='left')
        ctk.CTkButton(row, text='Open price history (CSV)', width=180,
                      command=self._open_csv).pack(side='left', padx=8)

    def append_log(self, line):
        self.log_box.configure(state='normal')
        self.log_box.insert('end', f"{time.strftime('%H:%M:%S')}  {line}\n")
        lines = int(self.log_box.index('end-1c').split('.')[0])
        if lines > LOG_MAX_LINES:
            self.log_box.delete('1.0', f'{lines - LOG_MAX_LINES}.0')
        self.log_box.see('end')
        self.log_box.configure(state='disabled')

    def _open_csv(self):
        if storage.LOG_FILE.exists():
            os.startfile(storage.LOG_FILE)
        else:
            messagebox.showinfo(APP_NAME, 'No price history yet - it is created after the first check.')

    # ----------------------------------------------------------------- settings
    def _build_settings(self, tab):
        form = ctk.CTkScrollableFrame(tab, label_text='Settings')
        form.pack(fill='both', expand=True)
        form.grid_columnconfigure(1, weight=1)
        self.set_interval = labeled(form, 'Check every (minutes)', 0, ctk.CTkEntry(form, width=120),
                                    'Minimum 5. Longer is gentler on the stores.')
        self.set_drop = labeled(form, 'Price-drop alert (%)', 1, ctk.CTkEntry(form, width=120),
                                'Alert when an in-stock price falls by at least this much')
        self.set_health = labeled(form, 'Warn after (empty checks)', 2, ctk.CTkEntry(form, width=120),
                                  'Warn when a store returns nothing this many checks in a row')
        hook = ctk.CTkFrame(form, fg_color='transparent')
        self.set_webhook = ctk.CTkEntry(hook, show='•')
        self.set_webhook.pack(side='left', fill='x', expand=True)
        ctk.CTkButton(hook, text='Show', width=60, fg_color='gray30',
                      command=lambda: self.set_webhook.configure(
                          show='' if self.set_webhook.cget('show') else '•')).pack(side='left', padx=6)
        ctk.CTkButton(hook, text='Send test', width=90, command=self._test_webhook).pack(side='left')
        labeled(form, 'Discord webhook URL', 3, hook,
                'Discord: Server Settings > Integrations > Webhooks')
        self.set_browser = labeled(form, 'Browser', 4, ctk.CTkComboBox(form, values=scrapers.BROWSER_CHOICES, width=220),
                                   'auto = built-in Chromium (works best). edge/chrome = installed browser')
        self.set_show_browser = tk.BooleanVar()
        labeled(form, '', 5, ctk.CTkCheckBox(form, text='Show the browser window while checking',
                                             variable=self.set_show_browser),
                'Watch what it does; can help on stores that block hidden browsers')
        self.set_autostart = tk.BooleanVar()
        labeled(form, '', 6, ctk.CTkCheckBox(form, text='Start checking automatically when the app opens',
                                             variable=self.set_autostart))
        self.set_popups = tk.BooleanVar()
        labeled(form, '', 7, ctk.CTkCheckBox(form, text='Show desktop pop-ups for alerts',
                                             variable=self.set_popups))
        self.set_theme = labeled(form, 'Theme', 8, ctk.CTkOptionMenu(form, values=['dark', 'light', 'system'],
                                                                    width=120))
        ctk.CTkButton(form, text='Save settings', command=self._save_settings).grid(row=9, column=1, sticky='w', pady=14)
        ctk.CTkLabel(form, text=f'Data folder: {self.data_dir}', text_color='gray60',
                     anchor='w').grid(row=10, column=0, columnspan=3, sticky='w', pady=(10, 0))

    def refresh_settings(self):
        s = self.config_data['settings']
        for entry, key, default in ((self.set_interval, 'check_interval_minutes', 30),
                                    (self.set_drop, 'alert_drop_percent', 5),
                                    (self.set_health, 'health_alert_after', 3),
                                    (self.set_webhook, 'discord_webhook_url', '')):
            self._wl_set_entry(entry, s.get(key, default))
        self.set_browser.set(s.get('browser', 'auto'))
        self.set_show_browser.set(s.get('show_browser_window', False))
        self.set_autostart.set(s.get('auto_start', True))
        self.set_popups.set(s.get('desktop_popups', True))
        self.set_theme.set(s.get('theme', 'dark'))

    def _save_settings(self):
        try:
            interval = float(self.set_interval.get())
            drop = float(self.set_drop.get())
            health = int(self.set_health.get())
        except ValueError:
            return messagebox.showwarning(APP_NAME, 'Interval, price drop and warning count must be numbers.')
        if interval < monitor.MIN_INTERVAL_MINUTES:
            return messagebox.showwarning(APP_NAME, f'Check every {monitor.MIN_INTERVAL_MINUTES} minutes or more.')
        browser = self.set_browser.get().strip() or 'auto'
        try:
            scrapers.launch_options(browser)
        except scrapers.BrowserNotFound as e:
            return messagebox.showwarning(APP_NAME, str(e))
        cfg = storage.load_config()
        s = cfg['settings']
        theme_changed = s.get('theme', 'dark') != self.set_theme.get()
        s.update(check_interval_minutes=interval, alert_drop_percent=drop, health_alert_after=health,
                 discord_webhook_url=self.set_webhook.get().strip(), browser=browser,
                 show_browser_window=self.set_show_browser.get(), auto_start=self.set_autostart.get(),
                 desktop_popups=self.set_popups.get(), theme=self.set_theme.get())
        self._save_config(cfg, 'Settings saved.')
        self.worker.reschedule(s)
        if theme_changed:
            ctk.set_appearance_mode(self.set_theme.get())
            self._style_tables()

    def _test_webhook(self):
        url = self.set_webhook.get().strip()
        if not url:
            return messagebox.showinfo(APP_NAME, 'Paste a Discord webhook URL first.')
        sample = Listing('Test item', 'example.com', 'GPU Hunter test alert - it works!',
                         'https://example.com', 123.45, '$123.45', True)

        def send():
            ok = Notifier(url).deals([(sample, 'restock', 'Test alert')])
            self.events.put(('webhook_test', ok))
        threading.Thread(target=send, daemon=True).start()

    # ----------------------------------------------------------------- actions
    def _save_config(self, cfg, message):
        try:
            storage.save_config(cfg)
        except OSError as e:
            return messagebox.showerror(APP_NAME, f'Could not save: {e}')
        self.config_data = cfg
        self.refresh_all()
        self.append_log(f'[*] {message}')

    def check_now(self):
        if not self.worker.running:
            self.worker.check_now()
            self.status.configure(text='Starting check…')

    def toggle_pause(self):
        self.worker.set_paused(not self.worker.paused)
        self._tick(reschedule=False)

    def stop_check(self):
        self.worker.stop_current()
        self.status.configure(text='Stopping after the current store…')

    def refresh_all(self):
        self.refresh_dashboard()
        self.refresh_watchlist()
        self.refresh_stores()
        self.refresh_alerts()
        self.refresh_settings()

    # ----------------------------------------------------------------- events
    def _poll_events(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind == 'log':
                    self.append_log(data)
                    if data.startswith('[*] ') and ' / ' in data:
                        self.current_job = data[4:]
                elif kind == 'pass_started':
                    self.current_job = ''
                    self._pending_alerts = []
                elif kind == 'pass_done':
                    self.app_state = data['state']
                    self.refresh_dashboard()
                    self.refresh_stores()
                    self.refresh_alerts()
                    self._flush_alerts()
                elif kind == 'alert':
                    self._pending_alerts.append(data)
                elif kind == 'notice':
                    if self.config_data['settings'].get('desktop_popups', True):
                        self.toast('Store problem' if data.startswith('⚠') else 'Notice', data)
                elif kind == 'error':
                    self.append_log(f'[!] {data}')
                elif kind == 'webhook_test':
                    (messagebox.showinfo if data else messagebox.showerror)(
                        APP_NAME, 'Test alert sent - check your Discord channel.' if data else
                        'Discord did not accept the test. Check the webhook URL (see the Log tab).')
        except queue.Empty:
            pass
        self.after(150, self._poll_events)

    def _tick(self, reschedule=True):
        w = self.worker
        if w.running:
            text = f'Checking…  {self.current_job}' if self.current_job else 'Checking…'
        elif w.paused:
            text = 'Paused - press Resume or Check now'
        elif w.next_run_at:
            left = max(0, int(w.next_run_at - time.time()))
            text = f'Next check in {left // 60}:{left % 60:02d}'
        else:
            text = 'Idle'
        self.status.configure(text=text)
        self.btn_pause.configure(text='Resume' if w.paused else 'Pause')
        self.btn_check.configure(state='disabled' if w.running else 'normal')
        self.btn_stop.configure(state='normal' if w.running else 'disabled',
                                fg_color='#b91c1c' if w.running else 'gray30')
        if reschedule:
            self.after(1000, self._tick)

    def _flush_alerts(self):
        """Pop-ups for this check's alerts: up to 3 individually, else one summary
        (a first run with a target price can match dozens of listings)."""
        alerts, self._pending_alerts = self._pending_alerts, []
        if not alerts or not self.config_data['settings'].get('desktop_popups', True):
            return
        if len(alerts) <= 3:
            for listing, kind, reason in alerts:
                self.toast(reason, f"{listing.name[:80]}\n{fmt_price(listing.price)} at {listing.retailer}",
                           listing.url)
        else:
            cheapest = min((a[0] for a in alerts if a[0].price is not None),
                           key=lambda l: l.price, default=alerts[0][0])
            self.toast(f'{len(alerts)} new deals found',
                       f"Cheapest: {fmt_price(cheapest.price)} at {cheapest.retailer}\nClick to see them all.",
                       on_click=lambda: (self.deiconify(), self.lift(), self.tabs.set('Alerts')))
        try:  # flash the taskbar button
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id())
            ctypes.windll.user32.FlashWindow(hwnd, True)
        except Exception:
            pass

    def toast(self, title, body, url=None, on_click=None):
        """Small always-on-top pop-up in the bottom-right corner; click to open."""
        t = ctk.CTkToplevel(self)
        t.overrideredirect(True)
        t.attributes('-topmost', True)
        frame = ctk.CTkFrame(t, corner_radius=10, border_width=2, border_color='#1f6aa5')
        frame.pack(fill='both', expand=True)
        ctk.CTkLabel(frame, text=title, font=ctk.CTkFont(size=14, weight='bold'),
                     anchor='w', wraplength=340, justify='left').pack(fill='x', padx=14, pady=(10, 2))
        ctk.CTkLabel(frame, text=body, anchor='w', wraplength=340,
                     justify='left').pack(fill='x', padx=14, pady=(0, 10))
        t.update_idletasks()
        self._toasts = [x for x in self._toasts if x.winfo_exists()]
        w, h = 380, max(90, t.winfo_reqheight())
        x = t.winfo_screenwidth() - w - 16
        y = t.winfo_screenheight() - 60 - (h + 10) * (len(self._toasts) + 1)
        t.geometry(f'{w}x{h}+{x}+{max(0, y)}')
        self._toasts.append(t)

        def click(_=None):
            if url:
                webbrowser.open(url)
            if on_click:
                on_click()
            t.destroy()
        for widget in [t, frame] + list(frame.winfo_children()):
            widget.bind('<Button-1>', click)
        t.after(10000, lambda: t.winfo_exists() and t.destroy())

    def on_close(self):
        msg = ('A check is running. Quit anyway?' if self.worker.running
               else 'Quit GPU Hunter? Price checks stop while it is closed.')
        if not messagebox.askyesno(APP_NAME, msg):
            return
        self.worker.shutdown()
        self.worker.thread.join(timeout=3)
        # A pass still running is abandoned: the worker thread is a daemon, and
        # Playwright's driver takes its browser down when this process exits.
        self.destroy()


def main():
    if sys.platform == 'win32':
        # Own taskbar identity, so Windows shows our icon (not python.exe's) when run from source.
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('GPUHunter.App')
        except (AttributeError, OSError):
            pass
    app = App()
    start_tab = os.environ.get('GPUHUNTER_TAB')  # handy for testing/screenshots
    if start_tab:
        app.tabs.set(start_tab)
    app.mainloop()


if __name__ == '__main__':
    main()
