"""Config, CSV history and alert state on disk.

Where files live:
  * Command line: next to the code, or in the folder named by GPUHUNTER_DATA
                  (seeded from the default config on first run) - what a
                  service uses. CONFIG_FILE / LOG_FILE / STATE_FILE still move
                  a single file.
  * Desktop app:  set_data_dir(%APPDATA%/GPUHunter), seeded from the bundled
                  default config on first run.
"""
import csv
import datetime
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

from common import log

# Code/resources dir. Inside a PyInstaller exe, bundled files live in sys._MEIPASS.
BASE_DIR = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
DEFAULT_CONFIG = BASE_DIR / 'config.json'

DATA_DIR = BASE_DIR
CONFIG_FILE = Path(os.environ.get('CONFIG_FILE', BASE_DIR / 'config.json'))
LOG_FILE = Path(os.environ.get('LOG_FILE', BASE_DIR / 'price_history.csv'))
STATE_FILE = Path(os.environ.get('STATE_FILE', BASE_DIR / 'state.json'))

CSV_HEADER = ['Timestamp', 'Item', 'Retailer', 'Product Name', 'URL', 'Price', 'Raw Price', 'In Stock']
TS_FMT = '%Y-%m-%d %H:%M:%S'
ALERT_HISTORY_MAX = 300


class ConfigError(Exception):
    pass


def set_data_dir(path):
    """Keep config/state/CSV in `path` (desktop app). Copies in the default
    config the first time so a fresh install has stores already set up."""
    global DATA_DIR, CONFIG_FILE, LOG_FILE, STATE_FILE
    DATA_DIR = Path(path)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE = DATA_DIR / 'config.json'
    LOG_FILE = DATA_DIR / 'price_history.csv'
    STATE_FILE = DATA_DIR / 'state.json'
    if not CONFIG_FILE.exists() and DEFAULT_CONFIG.exists():
        shutil.copyfile(DEFAULT_CONFIG, CONFIG_FILE)
    return DATA_DIR


def use_data_dir_from_env():
    """GPUHUNTER_DATA names one folder for config, state, CSV and the browser
    profile, so a service or a command-line run doesn't turn the repo's own
    config.json into its live settings or keep state next to the code. Does
    nothing when it is unset."""
    if os.environ.get('GPUHUNTER_DATA') and not any(
            os.environ.get(k) for k in ('CONFIG_FILE', 'LOG_FILE', 'STATE_FILE')):
        set_data_dir(os.environ['GPUHUNTER_DATA'])


use_data_dir_from_env()


def now_str():
    return datetime.datetime.now().strftime(TS_FMT)


def _read_json(path, default):
    if not path.exists():
        return default
    # utf-8-sig: Windows editors (Notepad, PowerShell) often save with a BOM.
    with open(path, 'r', encoding='utf-8-sig') as f:
        try:
            return json.load(f)
        except json.JSONDecodeError as e:
            # Fail loudly: silently treating a typo as "empty" hides the problem.
            raise ConfigError(f"{path} is not valid JSON: {e}") from None


def _write_json(path, data):
    # Write-then-rename so a crash mid-write can't leave a corrupt file.
    tmp = path.with_suffix('.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=4, ensure_ascii=False)
    os.replace(tmp, path)


def load_config():
    cfg = _read_json(CONFIG_FILE, None)
    if cfg is None:
        raise ConfigError(f"Config file not found: {CONFIG_FILE}")
    cfg.setdefault('settings', {})
    cfg.setdefault('retailers', [])
    cfg.setdefault('watchlist', [])
    return cfg


def save_config(cfg):
    _write_json(CONFIG_FILE, cfg)


# Keys that are the user's choice, not part of a store's definition: kept when a
# store's definition is updated, and changing them doesn't count as editing it.
_USER_STORE_KEYS = ('enabled', 'interval_minutes', '_base')


def _store_fingerprint(store):
    core = {k: v for k, v in store.items() if k not in _USER_STORE_KEYS}
    return hashlib.sha256(json.dumps(core, sort_keys=True).encode()).hexdigest()[:16]


def sync_store_defaults():
    """Bring built-in store definitions (selectors, URLs) up to date with the ones
    bundled in this version, so fixes reach existing installs - the config is
    otherwise only copied on first run. Keeps each store's on/off choice. A store
    the user edited (its definition no longer matches the version it came from)
    is left alone. Stores the user added are untouched. Returns updated names."""
    if not DEFAULT_CONFIG.exists() or DEFAULT_CONFIG.resolve() == CONFIG_FILE.resolve():
        return []
    bundled = _read_json(DEFAULT_CONFIG, {}).get('retailers', [])
    cfg = load_config()
    mine = {s.get('name'): i for i, s in enumerate(cfg['retailers'])}
    changed, dirty = [], False
    for store in bundled:
        new_fp = _store_fingerprint(store)
        i = mine.get(store['name'])
        if i is None:
            cfg['retailers'].append({**store, '_base': new_fp})
            changed.append(store['name'])
            continue
        current = cfg['retailers'][i]
        base = current.get('_base')
        # No _base: from before this sync existed, when stores could only come from defaults.
        untouched = base is None or _store_fingerprint(current) == base
        if not untouched:
            continue  # the user's own edits win
        if _store_fingerprint(current) != new_fp:
            updated = {**store, '_base': new_fp}
            for key in _USER_STORE_KEYS:
                if key != '_base' and key in current:
                    updated[key] = current[key]
            cfg['retailers'][i] = updated
            changed.append(store['name'])
        elif base != new_fp:
            current['_base'] = new_fp  # same definition; just record which version it is
            dirty = True
    if changed or dirty:
        save_config(cfg)
    if changed:
        log(f"[*] Updated built-in store settings: {', '.join(changed)}")
    return changed


def load_state():
    state = _read_json(STATE_FILE, {})
    state.setdefault('listings', {})
    state.setdefault('health', {})
    state.setdefault('alert_history', [])
    return state


def save_state(state):
    state['alert_history'] = state.get('alert_history', [])[-ALERT_HISTORY_MAX:]
    _write_json(STATE_FILE, state)


def ensure_csv_header():
    """Start a new CSV if the existing one uses an older column layout."""
    if not LOG_FILE.exists():
        return
    with open(LOG_FILE, 'r', newline='', encoding='utf-8-sig') as f:
        header = next(csv.reader(f), None)
    if header != CSV_HEADER:
        stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
        legacy = LOG_FILE.with_name(f"{LOG_FILE.stem}.legacy-{stamp}{LOG_FILE.suffix}")
        LOG_FILE.rename(legacy)
        log(f"[*] CSV columns changed; old log moved to {legacy.name}")


def append_listings(listings):
    if not listings:
        return
    ensure_csv_header()
    file_exists = LOG_FILE.is_file()
    ts = now_str()
    # BOM on a new file so Excel reads it as UTF-8 (otherwise "RTX™" -> "RTXâ„¢").
    with open(LOG_FILE, 'a', newline='', encoding='utf-8' if file_exists else 'utf-8-sig') as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow(CSV_HEADER)
        for l in listings:
            writer.writerow([ts, l.item, l.retailer, l.name, l.url,
                             '' if l.price is None else f"{l.price:.2f}",
                             l.raw_price, l.in_stock])
