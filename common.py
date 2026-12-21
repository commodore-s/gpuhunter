"""Shared helpers: the Listing type, text matching, logging, and a clean stop on a
signal. No browser or network code here."""
import os
import re
import signal
import sys
import threading
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

_log_sinks = []
_log_lock = threading.Lock()


def log(message):
    """All engine output goes through here: printed for the CLI, and also passed
    to any sink the GUI registers (sinks are called from the worker thread)."""
    try:
        print(message, flush=True)
    except UnicodeEncodeError:  # a console that can't show e.g. "⚠️": show "?" instead of crashing
        enc = getattr(sys.stdout, 'encoding', None) or 'ascii'
        print(message.encode(enc, 'replace').decode(enc), flush=True)
    with _log_lock:
        sinks = list(_log_sinks)
    for sink in sinks:
        try:
            sink(message)
        except Exception:
            pass


def add_log_sink(fn):
    with _log_lock:
        _log_sinks.append(fn)


def remove_log_sink(fn):
    with _log_lock:
        if fn in _log_sinks:
            _log_sinks.remove(fn)


def stop_on_signal(stop):
    """Ctrl+C and SIGTERM set `stop` (a threading.Event) instead of killing the
    process - a service manager's "stop" sends SIGTERM. The engine then ends the
    check in progress after its current store and saves it. A second signal goes
    down the usual way, at once."""
    def handler(signum, _frame):
        if stop.is_set():
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
        stop.set()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, handler)


@dataclass
class Listing:
    item: str            # watchlist item name, e.g. "RTX 5070 Ti"
    retailer: str        # e.g. "newegg.com"
    name: str            # product title as the retailer shows it
    url: str             # canonical product URL
    price: Optional[float]
    raw_price: str
    in_stock: bool
    store: str = ''      # store (retailer config) name, e.g. "bestbuy"
    not_new: bool = False  # the store's own data says refurbished / open box / pre-owned


# Dollars, then optional cents written as ".99", " .99" (split elements) or " 99"
# (superscript cents with no dot, e.g. B&H's "$1,599<sup>00</sup>").
PRICE_RE = re.compile(r'(\d{1,3}(?:,\d{3})+|\d+)(?:\s*\.\s*(\d{1,2})|\s+(\d{2})(?!\d))?')
# Lines like "(357)" or "4.5" are review counts / ratings, not product names.
JUNK_NAME_RE = re.compile(r'^[\s(\[]*[\d.,]+[)\]\s]*$')
AMAZON_ASIN_RE = re.compile(r'/(?:dp|gp/product)/([A-Z0-9]{10})')
# cm_sp: Newegg's sponsored-slot tag, which changes with the slot position every load.
TRACKING_PARAMS = ('ref', 'utm_', 'dib', 'qid', 'sr', 'keywords', 'crid', 'sprefix', 'cm_')


def parse_price(text):
    """'$1,099.99' -> 1099.99. Takes the first number, so ranges use the low end."""
    if not text:
        return None
    # Prices split across elements come out as "$ 1,499 .99" or "$1,599 00".
    m = PRICE_RE.search(' '.join(text.split()))
    if not m:
        return None
    dollars = m.group(1).replace(',', '')
    cents = m.group(2) or m.group(3) or '0'
    return float(f"{dollars}.{cents}")


def retailer_of(url):
    host = urlparse(url).hostname or ''
    return host.removeprefix('www.')


def canonical_url(url):
    """Strip per-search tracking junk so one product = one stable URL across runs."""
    parsed = urlparse(url)
    if 'amazon.' in (parsed.hostname or ''):
        m = AMAZON_ASIN_RE.search(parsed.path)
        if m:
            return f"https://{parsed.hostname}/dp/{m.group(1)}"
    if 'walmart.' in (parsed.hostname or '') and parsed.path.startswith('/ip/'):
        # /ip/<name>/<id> is the product; the query is all badges/tracking that changes.
        return parsed._replace(query='', fragment='').geturl()
    # Elsewhere keep meaningful params (e.g. Newegg's ?Item=) and drop tracking ones.
    query = '&'.join(kv for kv in parsed.query.split('&')
                     if kv and not kv.lower().startswith(TRACKING_PARAMS))
    return parsed._replace(query=query, fragment='').geturl()


def _term_regex(term):
    # "5070 ti" also matches "5070Ti" and "5070-Ti", but "ti" never matches inside "Edition".
    parts = [re.escape(p) for p in term.split()]
    return re.compile(r'(?<![a-z0-9])' + r'[\s\-]*'.join(parts) + r'(?![a-z0-9])', re.I)


def required_terms(item):
    """The item's `include` terms; if it has none, the model numbers in its search
    (words with a digit, e.g. "5080" from "RTX 5080") so a blank filter can't let
    every result through."""
    if item.get('include'):
        return item['include']
    return [w for w in (item.get('query') or '').split() if any(c.isdigit() for c in w)]


# What a title says when the product isn't new. Whole words only ("used" never
# matches "focused"); spacing/hyphen variants too ("open-box", "pre owned").
NOT_NEW_TERMS = ('refurbished', 'refurb', 'renewed', 'refreshed', 'used', 'open box', 'pre owned',
                 'recertified', 'reconditioned', 'remanufactured', 'restored', 'second hand')
_NOT_NEW_RES = [_term_regex(t) for t in NOT_NEW_TERMS]


def looks_not_new(name):
    return any(r.search(name) for r in _NOT_NEW_RES)


def name_matches(name, item):
    """All required terms present, no `exclude` term present (case-insensitive),
    and not a refurbished/used listing when the item is "New only"."""
    if any(not _term_regex(t).search(name) for t in required_terms(item)):
        return False
    if any(_term_regex(t).search(name) for t in item.get('exclude', [])):
        return False
    if item.get('new_only') and looks_not_new(name):
        return False
    return True


def price_ok(price, item):
    """False for listings priced under the item's min_price (accessories, scams)."""
    floor = item.get('min_price')
    return price is None or not floor or price >= floor


def under_target(listing, item):
    """In stock at or below the item's target price: the alerts that matter most."""
    target = item.get('max_price')
    return bool(listing.in_stock and target is not None and listing.price is not None
                and listing.price <= target)


def _minutes(hhmm):
    h, m = (hhmm or '').strip().split(':')
    h, m = int(h), int(m)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(hhmm)
    return h * 60 + m


def parse_hhmm(text):
    """'7:30' -> '07:30'; '' -> ''. Raises ValueError for anything else."""
    return '' if not (text or '').strip() else '%02d:%02d' % divmod(_minutes(text), 60)


def in_quiet_hours(settings, now):
    """Is `now` (a datetime) inside settings quiet_start..quiet_end? The window
    may cross midnight (23:00-07:00). Unset or invalid = never quiet."""
    try:
        start, end = _minutes(settings.get('quiet_start')), _minutes(settings.get('quiet_end'))
    except (ValueError, AttributeError):
        return False
    t = now.hour * 60 + now.minute
    return start <= t < end if start <= end else (t >= start or t < end)


def as_list(value):
    if not value:
        return []
    return [value] if isinstance(value, str) else list(value)


def clean_text(text):
    return ' '.join((text or '').split())


def fmt_price(p):
    """1234.5 -> '$1,234.50'; anything else (None: no price was shown) -> a dash."""
    return f"${p:,.2f}" if isinstance(p, (int, float)) else '—'
