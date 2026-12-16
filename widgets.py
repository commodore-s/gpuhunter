"""Small reusable pieces of the desktop UI."""
from tkinter import ttk

import customtkinter as ctk

import storage

ICON_FILE = storage.BASE_DIR / 'assets' / 'icon.ico'


def fmt_price(p):
    return f"${p:,.2f}" if isinstance(p, (int, float)) else '—'


def split_list(text):
    """'a, b\\nc' -> ['a', 'b', 'c'] (form fields that take a list)."""
    return [t.strip() for t in text.replace('\n', ',').split(',') if t.strip()]


def set_icon(window):
    """Title-bar/taskbar icon. CTkToplevel swaps in CustomTkinter's own icon ~200 ms
    after opening, so pop-up windows get ours again just after that."""
    if not ICON_FILE.exists():
        return
    window.iconbitmap(str(ICON_FILE))
    if isinstance(window, ctk.CTkToplevel):
        window.after(300, lambda: window.winfo_exists() and window.iconbitmap(str(ICON_FILE)))


def labeled(master, text, row, widget, hint=None):
    """Put `widget` in a label | widget | hint row of a grid form; returns the widget."""
    ctk.CTkLabel(master, text=text, anchor='w').grid(row=row, column=0, sticky='w', padx=(0, 12), pady=5)
    widget.grid(row=row, column=1, sticky='ew', pady=5)
    if hint:
        ctk.CTkLabel(master, text=hint, anchor='w', text_color='gray60',
                     font=ctk.CTkFont(size=11)).grid(row=row, column=2, sticky='w', padx=10)
    return widget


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
