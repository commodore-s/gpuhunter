# GPU Hunter

A desktop app that watches store prices and stock for the products you
choose. It alerts you on screen, and optionally on Discord, when something comes
back in stock or drops under your target price.

It has a window on Windows (`app.py`). On Linux it can instead run as a
background service (`daemon.py`) on a machine that is always on, with a
terminal interface (`tui.py`) that you attach to over SSH.

Stores: Best Buy, Newegg, Amazon, B&H Photo, ASUS, MSI, NVIDIA, Walmart.

## Features

- Any product works: search query, include/exclude words, target and minimum price.
- **New only** per item: skips refurbished, renewed, used and open-box listings
  (Newegg and Walmart flags from their own page data, plus title words elsewhere).
- Discord alerts with per-item mentions; messages that fail to send are retried.
- Quiet hours (only urgent alerts), per-store check intervals, system tray.
- Price/stock history as a CSV (rows on change plus a periodic snapshot).
- Fast and light: reads Newegg/Walmart embedded page data, blocks images and
  ad/tracker hosts, and keeps a saved browser profile so repeat loads are cached.

## Run from source

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```

On Linux or macOS the same with `.venv/bin/python`. Python 3.10 or newer.
The window itself needs tkinter, which some distributions ship separately
(`sudo apt install python3-tk` on Debian or Ubuntu).

Playwright's Chromium (~150 MB) is downloaded on the first check, or ahead of time with
`.\.venv\Scripts\python.exe -m playwright install --no-shell chromium`.

## Build the exe

```powershell
powershell -ExecutionPolicy Bypass -File build.ps1
```

This runs the offline test suite, then builds a single-file `dist\GPUHunter.exe`
with PyInstaller. Close GPU Hunter first: the old exe is locked while it runs.

## Run in the background (Linux)

The checks need no window, so they can run on a machine that is always on.
`daemon.py` keeps checking, stops cleanly when it is told to, and logs to
standard output, where systemd's journal keeps it. Clients talk to it over a
local socket (`ipc.py`), so you can log in over SSH to watch it or give orders.
Nothing graphical is involved: no desktop, no display.

### 1. Get the code and what it needs

```bash
git clone https://github.com/commodore-s/gpuhunter.git ~/gpuhunter
cd ~/gpuhunter
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

### 2. Let Chromium run

Playwright's Chromium is downloaded on the first check. The system libraries it
is built against are not. On Debian or Ubuntu this installs them:

```bash
sudo .venv/bin/python -m playwright install-deps chromium
```

On another distribution, do step 3 once: Chromium names any library it still
misses, and your package manager has it.

### 3. Check that it works by hand

```bash
GPUHUNTER_DATA=~/.local/share/gpuhunter .venv/bin/python monitor.py --once
```

This is one real check, with a line for every store. One that answers "the
store is blocking automated browsers" is left out of each check until it stops
(the rules at the end of this page).

### 4. Settings

`GPUHUNTER_DATA` names the folder that holds everything: `config.json`,
`price_history.csv`, `state.json` and the browser profile. It is created on
first use with a copy of this repo's `config.json`, and that copy is the one to
edit: the watchlist, the stores, the Discord webhook, the check interval, quiet
hours. The repo's own `config.json` is only the starting copy.

### 5. Run it as a systemd user service

Save this as `~/.config/systemd/user/gpuhunter.service`, creating the folder if
it doesn't exist yet. `%h` is your home folder; if the clone lives somewhere
else, change the three paths.

```ini
[Unit]
Description=GPU Hunter price/stock monitor

[Service]
WorkingDirectory=%h/gpuhunter
Environment=PYTHONUNBUFFERED=1 GPUHUNTER_DATA=%h/.local/share/gpuhunter
ExecStart="%h/gpuhunter/.venv/bin/python" "%h/gpuhunter/daemon.py"
Restart=on-failure
RestartSec=30
# On "stop", the check in progress first finishes the store it is reading.
TimeoutStopSec=180

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now gpuhunter   # start it now, and at every login
journalctl --user -u gpuhunter -f         # the log; Ctrl+C only leaves the log
```

A user service runs while you are logged in. To have it run from boot on,
whether anyone logs in or not:

```bash
sudo loginctl enable-linger "$USER"
```

From then on:

- `systemctl --user status gpuhunter` says how it is doing. Edits to
  `config.json` apply from the next check on; `systemctl --user restart gpuhunter`
  applies them at once, and is what you want after a `git pull` too.
- The first check starts a few seconds after the service does. If the machine
  boots before its network is up, that check fails and is retried at the next
  interval; add `ExecStartPre=/bin/sleep 30` to `[Service]` to wait for it.
- Clients find the daemon through `$XDG_RUNTIME_DIR/gpuhunter.sock`, which only
  your user can open. `GPUHUNTER_SOCKET` moves it elsewhere.

### 6. Use it from a terminal

Log in over SSH and attach the terminal interface, a client of the daemon:

```bash
~/gpuhunter/.venv/bin/python tui.py
```

It shows the dashboard, the alerts, every store's health, the log, and the
watchlist with the settings. The keys are listed at the bottom of the screen;
`1` to `5` switch tabs. `q` only leaves the screen: the daemon keeps checking.
`e` opens `config.json` in your `$EDITOR` and tells the daemon when you save,
and clicking a column header sorts by it. If GPU Hunter isn't running, the
screen says so, and how to start it.

`o` copies the selected row's link to the clipboard of the machine your
terminal runs on. The screen asks the terminal itself for that, so it works
over SSH with nothing installed on the server. Most modern terminals can
(iTerm2, kitty, Ghostty, WezTerm, Windows Terminal, GNOME's and other VTE
terminals); Apple's Terminal, mosh and a default xterm cannot. So the link is
also shown above the keys and printed once more when you leave, and product
names are clickable links where your terminal opens those.

To set off a check from a script (or to `pause`, `resume`, `stop`, or ask for
`status`), one line of Python does it:

```bash
cd ~/gpuhunter && .venv/bin/python -c "from ipc import Client; print(Client().ask('check_now'))"
```

### Without systemd

The same daemon runs in a terminal in the foreground. Ctrl+C, or a plain `kill`
of its PID, stops it cleanly: the check in progress first finishes the store it
is reading.

```bash
GPUHUNTER_DATA=~/.local/share/gpuhunter nohup .venv/bin/python daemon.py &
echo $! > /tmp/gpuhunter.pid    # to stop it later: kill "$(cat /tmp/gpuhunter.pid)"
```

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t .
```

On Linux or macOS: `.venv/bin/python -m unittest discover -s tests -t .`

## Data and secrets

The app keeps everything in `%APPDATA%\GPUHunter`: `config.json` (settings,
watchlist, Discord webhook), `price_history.csv`, `state.json` and
`browser-profile\`. The service does the same in the folder `GPUHUNTER_DATA`
names. The `config.json` in this repo is only the default that is
copied there on first run. **Never put a Discord webhook URL in it.**

## Code layout

| File | Purpose |
| --- | --- |
| `app.py` | CustomTkinter UI (Dashboard, Watchlist, Stores, Settings, Log) |
| `daemon.py` | The engine as a background service; logs to stdout, stops on SIGTERM |
| `ipc.py` | The daemon's Unix socket: the protocol, the server, and a client |
| `tui.py` | Terminal interface, a client of the daemon (Dashboard, Alerts, Stores, Log, Watchlist & settings) |
| `worker.py` | Background thread that runs check passes on a schedule |
| `monitor.py` | One check pass: searches, filtering, state, alerts, CSV; also a command-line loop |
| `scrapers.py` | Playwright browser, page loading, card and page-data extraction |
| `alerts.py` | Discord webhook messages, mentions, outbox |
| `storage.py` | Config, state and CSV on disk |
| `common.py` | Shared helpers: name matching, prices, quiet hours |
| `tray.py` | Win32 system tray icon (ctypes) |
| `widgets.py` | Small UI widgets |

## Rules this project follows

No CAPTCHA solving, stealth plugins or proxies. A store that shows a bot check is
skipped for that pass and tried again next time.
