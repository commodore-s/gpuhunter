# GPU Hunter

A Windows desktop app that watches store prices and stock for the products you
choose. It alerts you on screen, and optionally on Discord, when something comes
back in stock or drops under your target price.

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

Playwright's Chromium (~150 MB) is downloaded on the first check, or ahead of time with
`.\.venv\Scripts\python.exe -m playwright install --no-shell chromium`.

## Build the exe

```powershell
powershell -ExecutionPolicy Bypass -File build.ps1
```

This runs the offline test suite, then builds a single-file `dist\GPUHunter.exe`
with PyInstaller. Close GPU Hunter first: the old exe is locked while it runs.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t .
```

## Data and secrets

The app keeps everything in `%APPDATA%\GPUHunter`: `config.json` (settings,
watchlist, Discord webhook), `price_history.csv`, `state.json` and
`browser-profile\`. The `config.json` in this repo is only the default that is
copied there on first run. **Never put a Discord webhook URL in it.**

## Code layout

| File | Purpose |
| --- | --- |
| `app.py` | CustomTkinter UI (Dashboard, Watchlist, Stores, Settings, Log) |
| `worker.py` | Background thread that runs check passes on a schedule |
| `monitor.py` | One check pass: searches, filtering, state, alerts, CSV |
| `scrapers.py` | Playwright browser, page loading, card and page-data extraction |
| `alerts.py` | Discord webhook messages, mentions, outbox |
| `storage.py` | Config, state and CSV on disk |
| `common.py` | Shared helpers: name matching, prices, quiet hours |
| `tray.py` | Win32 system tray icon (ctypes) |
| `widgets.py` | Small UI widgets |

## Rules this project follows

No CAPTCHA solving, stealth plugins or proxies. A store that shows a bot check is
skipped for that pass and tried again next time.
