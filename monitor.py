"""GPU Hunter engine + command-line mode.

The desktop app (app.py) drives run_once() from a worker thread. This file also
runs on its own without the GUI:

    python monitor.py            # loop forever, every settings.check_interval_minutes
    python monitor.py --once     # one pass and exit
    python monitor.py --test-alert

Files live next to the code, or in the folder named by GPUHUNTER_DATA. Ctrl+C
and SIGTERM (what `systemctl stop` sends) end the check in progress after its
current store instead of killing the process, so nothing is left half-written.

Discord webhook: settings.discord_webhook_url in config.json, or the
DISCORD_WEBHOOK_URL environment variable (which wins if set).
"""
import argparse
import datetime
import math
import os
import random
import signal
import threading
import time

import storage
from alerts import Notifier, evaluate
from common import Listing, in_quiet_hours, log, name_matches, price_ok, under_target

MIN_INTERVAL_MINUTES = 5  # guard against a typo like 0.5 hammering every retailer
STORE_GAP_S = (20, 40)    # seconds between two searches at the same store
SEARCH_GAP_S = (1, 2.5)   # between searches at different stores
HISTORY_SNAPSHOT_HOURS = 6  # unchanged listings still get a CSV row this often
STALE_DAYS = 7
PROFILE_DIR_NAME = 'browser-profile'  # in the data folder: cookies + cache kept between checks


def _pause(seconds, should_stop):
    """Sleep in short steps so Stop / closing the app doesn't wait it out."""
    steps = max(0, math.ceil(seconds / 0.5))
    for i in range(steps):
        if should_stop():
            return
        time.sleep(min(0.5, seconds - i * 0.5))


def _age_s(timestamp):
    """Seconds since a state timestamp; infinite if missing or unreadable."""
    try:
        return (datetime.datetime.now() - datetime.datetime.strptime(timestamp, storage.TS_FMT)).total_seconds()
    except (TypeError, ValueError):
        return math.inf


def make_notifier(settings, **callbacks):
    webhook = os.environ.get('DISCORD_WEBHOOK_URL') or settings.get('discord_webhook_url')
    return Notifier(webhook, quiet=in_quiet_hours(settings, datetime.datetime.now()), **callbacks)


def store_due(retailer_cfg, state):
    """Stores with their own `interval_minutes` are searched only when that much
    time has passed since their last search (a minute early is fine: checks are
    jittered, and waiting a whole extra check for one minute would be worse)."""
    every = float(retailer_cfg.get('interval_minutes') or 0)
    if every <= 0:
        return True
    last = state.get('store_runs', {}).get(retailer_cfg['name'])
    return _age_s(last) >= every * 60 - min(60, every * 6)


def listing_is_stale(entry, state):
    """Missing from the latest search of its store for its item. A store that
    was skipped (not due, blocked) leaves its listings current."""
    health = state.get('health', {}).get(f"{entry.get('store')} / {entry.get('item')}", {})
    searched = health.get('last_ok') if entry.get('store') else state.get('last_pass')
    return bool(searched and entry.get('last_seen', '') < searched)


def interval_minutes(settings):
    interval = float(settings.get('check_interval_minutes', 0) or 0)
    if 0 < interval < MIN_INTERVAL_MINUTES:
        log(f"[!] check_interval_minutes={interval} is below {MIN_INTERVAL_MINUTES}; "
            f"using {MIN_INTERVAL_MINUTES}")
        interval = MIN_INTERVAL_MINUTES
    return interval


def enabled(entries):
    return [e for e in entries if e.get('enabled', True)]


def applies(item, retailer_cfg):
    only = item.get('retailers')
    if only and retailer_cfg['name'] not in only:
        return False
    # Retailers without a usable search (search_url omitted) are only checked for
    # items that give their own URL for that store under "urls".
    return bool(retailer_cfg.get('search_url') or (item.get('urls') or {}).get(retailer_cfg['name']))


def validate_retailer(r):
    missing = [k for k in ('name', 'item_selector') if not r.get(k)]
    if not r.get('result_price_selector') and not r.get('price_selector'):
        missing.append('result_price_selector or price_selector')
    if r.get('extractor'):
        from scrapers import EXTRACTORS
        if r['extractor'] not in EXTRACTORS:
            missing.append(f"a known extractor (one of {', '.join(EXTRACTORS)})")
    return missing


def _record_health(state, notifier, key, result_count, error, threshold, matched=0, unloaded=0):
    """Track each store/item pair. Warn once when it keeps returning nothing
    (stale selectors, bot blocks), and once more when it recovers."""
    h = state['health'].setdefault(key, {'failures': 0, 'alerted': False})
    h['last_checked'] = storage.now_str()
    h['last_count'] = result_count
    h['last_matched'] = matched
    h['last_unloaded'] = unloaded
    if error or result_count == 0:
        h['failures'] += 1
        h['last_error'] = error or 'no results on page'
        if h['failures'] >= threshold and not h['alerted']:
            notifier.text(f"⚠️ {key}: no results for {h['failures']} checks in a row "
                          f"({h['last_error']}). Selectors may be stale or the site is blocking.")
            h['alerted'] = True
    else:
        if h['alerted']:
            notifier.text(f"✅ {key}: working again.")
        h.update(failures=0, alerted=False, last_error=None, last_ok=storage.now_str())


def _apply_latest_filters(listings, state, watchlist):
    """A pass takes minutes; if the watchlist was edited meanwhile (e.g. a "Must
    contain" term added), judge the results by the filters as they are *now*.
    Also drops saved listings that no longer fit their item, so the dashboard
    doesn't keep showing them."""
    items = {i.get('name'): i for i in watchlist}

    def fits(item_name, name, price, not_new=False):
        item = items.get(item_name)
        return (item is not None and name_matches(name or '', item) and price_ok(price, item)
                and not (item.get('new_only') and not_new))

    kept = [l for l in listings if fits(l.item, l.name, l.price, l.not_new)]
    if len(kept) < len(listings):
        log(f"[*] Skipped {len(listings) - len(kept)} result(s) under the item's minimum price, "
            "not new, or not matching filters edited during the check")
    stale = [k for k, v in state['listings'].items()
             if not fits(v.get('item'), v.get('name'), v.get('price'), v.get('not_new', False))]
    for k in stale:
        del state['listings'][k]
    return kept


def run_once(config, state, notifier, should_stop=lambda: False, latest_watchlist=None,
             force=False):
    """One full pass over every enabled item x store. Updates `state` in place,
    appends to the CSV, sends alerts. Returns a summary dict.

    latest_watchlist: optional callable returning the watchlist as saved right
    now, read after scraping so edits made during the pass still apply.
    force: search every store, ignoring per-store intervals ("Check now")."""
    settings = config['settings']
    items = enabled(config['watchlist'])
    retailers = enabled(config['retailers'])
    threshold = settings.get('health_alert_after', 3)
    summary = {'listings': [], 'alerts': [], 'stopped': False}
    if not items:
        log("[-] Watchlist is empty (or every item is disabled).")
        return summary

    scraped = []
    for r in retailers:
        missing = validate_retailer(r)
        if missing:
            log(f"[-] {r.get('name')}: skipping, missing {', '.join(missing)}")
        elif not force and not store_due(r, state):
            log(f"[*] {r['name']}: not due (checked every {r['interval_minutes']:g} min)")
        else:
            scraped.append(r)
    # Item by item, so one store's searches are spread across the pass instead of
    # back to back: a second quick hit is what trips Walmart's and B&H's bot checks.
    # Which item goes first rotates every pass: those stores often allow only one
    # search per check, and this way that search isn't always the same item's.
    turn = state.get('pass_count', 0) % len(items)
    state['pass_count'] = state.get('pass_count', 0) + 1
    ordered = items[turn:] + items[:turn]
    jobs = [(r, i) for i in ordered for r in scraped if applies(i, r)]
    log(f"[*] Checking {len(items)} item(s) across {len(scraped)} store(s) ({len(jobs)} searches)")
    notifier.resend(state.pop('outbox', []))

    all_listings = []
    if jobs:
        from scrapers import BlockedOrChanged, BrowserScraper
        last_hit, blocked = {}, set()
        # Beside state.json: the data folder in the app, wherever STATE_FILE points from the command line.
        profile = (storage.STATE_FILE.parent / PROFILE_DIR_NAME) if settings.get('keep_browser_profile', True) else None
        with BrowserScraper(settings.get('browser', 'auto'),
                            headless=not settings.get('show_browser_window', False),
                            profile_dir=profile) as browser:
            for n, (r, item) in enumerate(jobs):
                if should_stop():
                    break
                key = f"{r['name']} / {item['name']}"
                if r['name'] in blocked:
                    # Asking again minutes later only prolongs the block; health is
                    # left as the failed search recorded it.
                    log(f"[*] {key}: skipped, the store blocked this check earlier")
                    continue
                # Different stores can follow each other quickly; the same store waits.
                since = time.monotonic() - last_hit.get(r['name'], -1e9)
                _pause(max(random.uniform(*STORE_GAP_S) - since, random.uniform(*SEARCH_GAP_S) if n else 0),
                       should_stop)
                if should_stop():
                    break
                log(f"[*] {key}")
                state.setdefault('store_runs', {})[r['name']] = storage.now_str()
                try:
                    listings, count = browser.search(r, item)
                    for l in listings:
                        l.store = r['name']
                    all_listings.extend(listings)
                    for url in getattr(browser, 'skipped_not_new', ()):
                        state['listings'].pop(f"{item['name']}|{url}", None)
                    _record_health(state, notifier, key, count, None, threshold,
                                   matched=len(listings), unloaded=browser.last_unloaded)
                except Exception as e:
                    msg = str(e).splitlines()[0] if str(e) else type(e).__name__
                    log(f"    [!] {type(e).__name__}: {msg}")
                    _record_health(state, notifier, key, 0, msg[:150], threshold)
                    if isinstance(e, BlockedOrChanged):
                        if e.blocked:
                            blocked.add(r['name'])
                    else:
                        try:
                            browser.recover()
                        except Exception as e2:
                            log(f"    [!] Couldn't reopen the browser tab: {e2}")
                finally:
                    last_hit[r['name']] = time.monotonic()
        if should_stop():
            log("[*] Stopped before finishing this check.")
            summary['stopped'] = True

    # --- Compare with last run, alert, persist ---------------------------------
    watchlist = config['watchlist']
    if latest_watchlist:
        try:
            watchlist = latest_watchlist()
        except Exception as e:  # unreadable mid-edit: the pass's own copy will do
            log(f"[?] Couldn't re-read the watchlist ({e}); using the one this check started with")
    all_listings = _apply_latest_filters(all_listings, state, watchlist)
    alerts = []
    items_by_name = {i['name']: i for i in items}
    items_by_name.update((i['name'], i) for i in watchlist if i.get('name') in items_by_name)
    now = storage.now_str()
    snapshot_s = float(settings.get('history_snapshot_hours', HISTORY_SNAPSHOT_HOURS)) * 3600
    to_log = []
    for l in all_listings:
        key = f"{l.item}|{l.url}"
        prev = state['listings'].get(key)
        item = items_by_name[l.item]
        verdict = evaluate(l, prev, item, settings)
        if verdict and item.get('alert_stores') and l.store not in item['alert_stores']:
            verdict = None  # tracked and shown, but this item only alerts from other stores
        if verdict:
            alerts.append((l, *verdict))
            state['alert_history'].append({
                'time': now, 'kind': verdict[0], 'reason': verdict[1], 'item': l.item,
                'retailer': l.retailer, 'name': l.name, 'url': l.url, 'price': l.price})
        # The CSV gets a row when something changed, plus a periodic snapshot -
        # not every product every check (that was ~6 MB a day at 5 minutes).
        last_logged = (prev or {}).get('last_logged')
        changed = prev is None or prev.get('price') != l.price or prev.get('in_stock') != l.in_stock
        if changed or snapshot_s <= 0 or _age_s(last_logged) >= snapshot_s:
            to_log.append(l)
            last_logged = now
        state['listings'][key] = {
            'item': l.item, 'store': l.store, 'retailer': l.retailer, 'name': l.name, 'url': l.url,
            'not_new': l.not_new,
            'price': l.price, 'in_stock': l.in_stock, 'last_seen': now, 'last_logged': last_logged,
        }
    state['last_pass'] = now
    # Products not seen for a week are gone from the store's results: drop them.
    for k in [k for k, v in state['listings'].items() if _age_s(v.get('last_seen')) > STALE_DAYS * 86400]:
        del state['listings'][k]

    for l in all_listings:
        stock = 'IN STOCK' if l.in_stock else 'OUT'
        price = f"${l.price:,.2f}" if l.price is not None else 'n/a'
        log(f"    {stock:8} {price:>10}  {l.retailer:16} {l.name[:60]}")

    storage.append_listings(to_log)
    notifier.deals(alerts, urgent=lambda l: under_target(l, items_by_name[l.item]),
                   mentions=lambda l: (items_by_name[l.item].get('discord_mentions', [])
                                       if under_target(l, items_by_name[l.item]) else []))
    if notifier.unsent:
        state['outbox'] = notifier.unsent  # Discord unreachable: try again next check
        log(f"[!] {len(notifier.unsent)} Discord message(s) not delivered; will retry next check")
    storage.save_state(state)
    log(f"[+] Found {len(all_listings)} listing(s), {len(to_log)} new or changed logged, "
        f"{len(alerts)} alert(s)")
    summary.update(listings=all_listings, alerts=alerts)
    return summary


def _stop_on_signal(stop):
    """Ctrl+C and SIGTERM ask the engine to stop instead of killing the process
    (a service manager's "stop" sends SIGTERM): the check in progress ends after
    its current store and is saved, and the wait between checks is cut short.
    A second signal goes down the usual way, at once."""
    def handler(signum, _frame):
        if stop.is_set():
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
        stop.set()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, handler)


def main():
    parser = argparse.ArgumentParser(description="Price/stock monitor with Discord alerts")
    parser.add_argument('--once', action='store_true',
                        help="single pass even if check_interval_minutes is set")
    parser.add_argument('--test-alert', action='store_true',
                        help="send a sample alert to Discord and exit")
    args = parser.parse_args()

    if args.test_alert:
        notifier = make_notifier(storage.load_config()['settings'])
        if not notifier.webhook_url:
            raise SystemExit("[-] No Discord webhook set (settings.discord_webhook_url)")
        sample = Listing('Test item', 'example.com', 'GPU Hunter test alert - it works!',
                         'https://example.com', 123.45, '$123.45', True)
        notifier.deals([(sample, 'restock', 'Test alert')])
        return

    stop = threading.Event()
    _stop_on_signal(stop)
    while not stop.is_set():
        try:
            config = storage.load_config()  # re-read each pass so edits apply without a restart
            state = storage.load_state()
        except storage.ConfigError as e:
            raise SystemExit(f"[-] {e}")
        started = time.monotonic()
        try:
            run_once(config, state, make_notifier(config['settings']), should_stop=stop.is_set,
                     latest_watchlist=lambda: storage.load_config()['watchlist'])
        except Exception as e:
            log(f"[!] Run failed: {type(e).__name__}: {e}")
        log(f"[+] Pass complete in {time.monotonic() - started:.0f}s")

        if stop.is_set():
            break
        interval = interval_minutes(config['settings'])
        if args.once or interval <= 0:
            return
        # Jitter so requests don't land at the exact same second every cycle.
        sleep_s = interval * 60 * random.uniform(0.85, 1.15)
        log(f"[*] Next check in {sleep_s / 60:.1f} min")
        _pause(sleep_s, stop.is_set)  # in short steps, so "stop" doesn't wait the interval out
    log("\n[*] Stopped.")


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        log("\n[*] Stopped.")
