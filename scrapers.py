"""Scraping for retailers, driving Playwright's Chromium.

Playwright's own Chromium matters: retailer bot protection (Best Buy's Akamai,
B&H's Cloudflare) blocked the installed Edge driven over raw DevTools, but lets
this through.
"""
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote_plus, urljoin

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

from common import (JUNK_NAME_RE, Listing, as_list, canonical_url, clean_text, log,
                    name_matches, parse_price, retailer_of)

BROWSER_CHOICES = ['auto', 'edge', 'chrome']

# Inside the packaged exe Playwright would look for Chromium in the exe's temporary
# unpack folder (new on every launch). Point it at the normal per-user location,
# %LOCALAPPDATA%\ms-playwright, so the one-time download is found on every run.
if getattr(sys, 'frozen', False) and not os.environ.get('PLAYWRIGHT_BROWSERS_PATH'):
    os.environ['PLAYWRIGHT_BROWSERS_PATH'] = os.path.join(
        os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'), 'ms-playwright')


class BrowserNotFound(Exception):
    pass


def launch_options(pref):
    """Playwright launch kwargs for the Browser setting: 'auto' = Playwright's own
    Chromium (most reliable), 'edge'/'chrome' = the installed browser, or a path."""
    pref = (pref or 'auto').strip()
    key = pref.lower()
    if key in ('auto', 'chromium'):
        return {'channel': 'chromium'}
    if key in ('edge', 'msedge'):
        return {'channel': 'msedge'}
    if key == 'chrome':
        return {'channel': 'chrome'}
    if not Path(pref).is_file():
        raise BrowserNotFound(f"No browser at {pref!r}. Use auto, edge, chrome or a full path to the .exe.")
    return {'executable_path': pref}


def _driver_command():
    from playwright._impl._driver import compute_driver_executable, get_driver_env
    node, cli = compute_driver_executable()
    return [node, cli], get_driver_env()


def _no_window():
    return subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0


def chromium_installed():
    """Is Playwright's Chromium downloaded? (Checked without starting a browser.)"""
    try:
        with sync_playwright() as p:
            return Path(p.chromium.executable_path).is_file()
    except Exception:
        return False


def install_chromium(on_line=log):
    """Download Playwright's Chromium (~150 MB, once per machine, into
    %LOCALAPPDATA%\\ms-playwright). Returns True on success."""
    cmd, env = _driver_command()
    # --no-shell: skip the separate "headless shell" build (~290 MB) - we only use
    # full Chromium (channel='chromium'), which bot protection treats far better.
    proc = subprocess.Popen(cmd + ['install', '--no-shell', 'chromium'], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding='utf-8', errors='replace', creationflags=_no_window())
    last = ''
    for line in proc.stdout:
        line = re.sub(r'\x1b\[[0-9;]*m', '', line).strip()  # drop terminal colour codes
        # Progress bars print a line per percent; only pass on the milestones.
        if line and ('%' not in line or line.endswith('100% of')) and line != last:
            on_line(line)
            last = line
    return proc.wait() == 0


def check_browser(pref):
    """Raise BrowserNotFound with a readable message if the setting can't work."""
    opts = launch_options(pref)
    if opts.get('channel') == 'chromium' and not chromium_installed():
        raise BrowserNotFound("Playwright's Chromium isn't downloaded yet; it will be fetched on the next check.")

DEFAULT_MAX_ITEMS = 10

# Reads every result card in one go and returns plain data, so nothing goes
# stale when the page re-renders or navigates.
READ_CARDS_JS = r"""
(cfg) => [...document.querySelectorAll(cfg.item)].map(card => {
  const link = card.querySelector(cfg.link);
  let name = '';
  if (cfg.name) {
    // First *non-empty* match: image links often share the title link's class.
    for (const el of card.querySelectorAll(cfg.name)) {
      const t = (el.innerText || '').trim();
      if (t) { name = t; break; }
    }
  }
  if (!name) {
    // Otherwise the longest link text is almost always the title.
    for (const a of card.querySelectorAll('a')) {
      const t = (a.getAttribute('title') || a.innerText || '').trim();
      if (t.length > name.length) name = t;
    }
  }
  return {
    href: link ? link.getAttribute('href') : null,
    name,
    prices: cfg.price ? [...card.querySelectorAll(cfg.price)].map(e => e.innerText || '') : [],
    text: card.innerText || '',
  };
})
"""

# How many cards currently show a price: used to wait until lazy-loaded cards settle.
PRICED_COUNT_JS = r"""
(cfg) => [...document.querySelectorAll(cfg.item)]
  .filter(c => [...c.querySelectorAll(cfg.price)].some(e => /\d/.test(e.innerText || ''))).length
"""

PRODUCT_PAGE_JS = r"""
(cfg) => {
  const scope = cfg.scope ? document.querySelector(cfg.scope) : null;
  return {
    prices: [...document.querySelectorAll(cfg.price)].map(e => e.innerText || ''),
    scopeText: scope ? scope.innerText : document.body.innerText,
    title: document.title || '',
  };
}
"""


def polite_pause():
    time.sleep(random.uniform(2, 5))


def _first_price(texts):
    """First text that actually contains a number: selectors often also hit
    empty placeholder/label elements that share the class name."""
    for text in texts:
        text = clean_text(text)
        price = parse_price(text)
        if price is not None:
            return text, price
    return '', None


def _says_out_of_stock(text, retailer_cfg):
    """Explicit out-of-stock wording (availability_text) present."""
    text = text.lower()
    return any(p.lower() in text for p in as_list(retailer_cfg.get('availability_text')))


def _is_out_of_stock(text, retailer_cfg):
    # Explicit out-of-stock wording always counts (e.g. B&H shows "Add to Cart"
    # on backordered items, so the button alone isn't proof of stock).
    if _says_out_of_stock(text, retailer_cfg):
        return True
    # Positive signal when configured: "in stock only if it says Add to cart"
    # is far more reliable than enumerating every Sold Out/Unavailable wording.
    in_stock_phrases = as_list(retailer_cfg.get('in_stock_text'))
    if in_stock_phrases:
        return not any(p.lower() in text.lower() for p in in_stock_phrases)
    return False


def _fallback_name(card_text):
    for line in card_text.splitlines():
        line = line.strip()
        if line and not JUNK_NAME_RE.match(line):
            return line
    return ''


def item_url(item, retailer_cfg):
    """The page to scan for this item at this retailer: the item's own URL for
    that retailer if it gives one (e.g. a category page, for stores whose search
    is broken), otherwise the retailer's search_url with the query filled in."""
    override = (item.get('urls') or {}).get(retailer_cfg['name'])
    if override:
        return override
    if not retailer_cfg.get('search_url'):
        return None
    return retailer_cfg['search_url'].format(query=quote_plus(item['query']))


class BrowserScraper:
    def __init__(self, browser='auto', headless=True):
        self.browser_pref = browser
        self.headless = headless
        self.last_unloaded = 0

    def __enter__(self):
        opts = launch_options(self.browser_pref)
        if opts.get('channel') == 'chromium' and not chromium_installed():
            log("Downloading Playwright's Chromium (one-time, ~150 MB)...")
            if not install_chromium() or not chromium_installed():
                raise BrowserNotFound("Couldn't download Chromium - check the internet connection.")
        self._pw = sync_playwright().start()
        try:
            # channel='chromium' = the full browser in new headless mode, not the
            # stripped headless shell that bot protection spots straight away.
            self.browser = self._pw.chromium.launch(headless=self.headless, **opts)
            major = self.browser.version.split('.')[0]
            self.context = self.browser.new_context(
                user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                            f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"),
                viewport={'width': 1920, 'height': 1080},
                locale='en-US',
            )
            self.page = self.context.new_page()
        except PlaywrightError as e:
            self._pw.stop()
            raise BrowserNotFound(f"Couldn't start the browser ({self.browser_pref}): "
                                  f"{str(e).splitlines()[0]}") from e
        return self

    def __exit__(self, *exc):
        try:
            self.context.close()
            self.browser.close()
        except Exception:
            pass
        self._pw.stop()

    def search(self, retailer_cfg, item):
        """Search one retailer for one watchlist item. Returns (listings, result_count).

        result_count is how many result cards the page had at all (before
        filtering) - 0 usually means a stale selector or a bot block.
        """
        url = item_url(item, retailer_cfg)
        self.last_unloaded = 0
        if retailer_cfg.get('result_price_selector'):
            return self._search_results_only(url, retailer_cfg, item)

        cards = self._load_results(url, retailer_cfg)
        found, skipped, _ = self._read_cards(cards, url, retailer_cfg, item)
        log(f"    {len(cards)} results, {len(found)} matched "
            f"({skipped} filtered out by include/exclude)")
        listings = []
        for product_url, name in found:
            polite_pause()
            try:
                listing = self._check_product_page(product_url, name, item, retailer_cfg)
                if listing:
                    listings.append(listing)
            except Exception as e:
                log(f"    [!] Error on {product_url}: {e}")
        return listings, len(cards)

    def _search_results_only(self, url, retailer_cfg, item):
        """Prices read straight off the results page. If some matching cards didn't
        finish loading (bot protection killing some data requests), reload up to
        `retries` times and merge: each attempt tends to fill in different cards."""
        max_items = item.get('max_items', retailer_cfg.get('max_items', DEFAULT_MAX_ITEMS))
        merged, card_count, skipped, unknown = {}, 0, 0, 0
        attempts = 1 + retailer_cfg.get('retries', 0)
        attempt = 0
        for attempt in range(attempts):
            if attempt:
                polite_pause()
            cards = self._load_results(url, retailer_cfg)
            card_count = max(card_count, len(cards))
            found, skipped, unknown = self._read_cards(cards, url, retailer_cfg, item)
            for l in found:
                prev = merged.get(l.url)
                # A priced reading beats a no-price "sold out" one.
                if prev is None or (prev.price is None and l.price is not None):
                    merged[l.url] = l
            if not unknown:
                break
        listings = list(merged.values())[:max_items]
        self.last_unloaded = unknown  # shown as "partly blocked" on the Stores tab
        note = f", {unknown} with no readable price" if unknown else ''
        tries = f" after {attempt + 1} loads" if attempt else ''
        log(f"    {card_count} results, {len(listings)} matched{tries} "
            f"({skipped} filtered out by include/exclude{note})")
        return listings, card_count

    def _load_results(self, url, retailer_cfg):
        page = self.page
        page.goto(url, timeout=60000, wait_until='domcontentloaded')
        # 'attached': the first card may be hidden (carousel/sponsored) yet still valid.
        page.wait_for_selector(retailer_cfg['item_selector'], state='attached', timeout=15000)
        if retailer_cfg.get('settle_ms'):
            # JS-heavy pages render the card shells first and fill prices in after.
            page.wait_for_timeout(retailer_cfg['settle_ms'])
        if retailer_cfg.get('scroll'):
            # Lazy-loaded grids only fill in cards that have been scrolled into view.
            for _ in range(8):
                page.mouse.wheel(0, 1200)
                page.wait_for_timeout(700)
            self._wait_until_stable(retailer_cfg)
        return page.evaluate(READ_CARDS_JS, {
            'item': retailer_cfg['item_selector'],
            'link': retailer_cfg.get('link_selector', 'a[href]'),
            'name': retailer_cfg.get('name_selector'),
            'price': retailer_cfg.get('result_price_selector'),
        })

    def _wait_until_stable(self, retailer_cfg, max_wait=10.0):
        """Wait until the number of priced cards stops changing (max ~10 s)."""
        sel = retailer_cfg.get('result_price_selector')
        if not sel:
            return
        cfg = {'item': retailer_cfg['item_selector'], 'price': sel}
        deadline = time.monotonic() + max_wait
        last, stable = -1, 0
        while time.monotonic() < deadline and stable < 3:
            count = self.page.evaluate(PRICED_COUNT_JS, cfg)
            stable = stable + 1 if count == last else 0
            last = count
            self.page.wait_for_timeout(700)

    def _read_cards(self, cards, url, retailer_cfg, item):
        """Turn card snapshots into Listings (result-price mode) or (url, name)
        pairs (product-page mode). Returns (found, skipped_by_filters, unknown_no_price)."""
        result_price_mode = bool(retailer_cfg.get('result_price_selector'))
        max_items = item.get('max_items', retailer_cfg.get('max_items', DEFAULT_MAX_ITEMS))
        retrying = retailer_cfg.get('retries', 0) > 0
        seen, found, skipped, unknown = set(), [], 0, 0

        for card in cards:
            href = card.get('href')
            if not href or href.startswith(('#', 'javascript:')):
                # On stores that fill cards in after load (those with `retries`), a card
                # with no link yet is an unloaded placeholder: count it so we retry.
                if retrying and result_price_mode:
                    unknown += 1
                continue
            product_url = canonical_url(urljoin(url, href))
            if product_url in seen:
                continue
            seen.add(product_url)

            name = clean_text(card.get('name')) or _fallback_name(card.get('text', ''))
            if not name or not name_matches(name, item):
                skipped += 1
                continue

            if result_price_mode:
                raw, price = _first_price(card.get('prices', []))
                text = card.get('text', '')
                if price is None and not _says_out_of_stock(text, retailer_cfg):
                    # No price and no explicit "sold out": a card that hasn't finished
                    # loading, or "see price in cart". Logging it as OUT would trigger
                    # a false "back in stock" alert once it does load next time.
                    unknown += 1
                    continue
                oos = _is_out_of_stock(text, retailer_cfg)
                found.append(Listing(item['name'], retailer_of(product_url), name,
                                     product_url, price, raw, not oos))
            else:
                found.append((product_url, name))  # price comes from the product page
            if len(found) >= max_items:
                break
        return found, skipped, unknown

    def _check_product_page(self, url, name, item, retailer_cfg):
        page = self.page
        page.goto(url, timeout=30000, wait_until='domcontentloaded')
        price_selector = retailer_cfg['price_selector']
        try:
            page.wait_for_selector(price_selector, state='attached', timeout=10000)
        except PlaywrightTimeout:
            pass  # might simply be out of stock / no price shown; handled below

        # Scope the out-of-stock check to one element when we can: "Out of stock"
        # in a "related items" carousel shouldn't mark *this* item OOS.
        snap = page.evaluate(PRODUCT_PAGE_JS, {'price': price_selector,
                                           'scope': retailer_cfg.get('availability_selector')})
        name = name or clean_text(snap['title']) or retailer_of(url)
        oos = _is_out_of_stock(snap['scopeText'], retailer_cfg)
        raw, price = _first_price(snap['prices'])
        if price is None and not oos:
            log(f"    [?] No price found on {url} - selector may be stale, or the page was blocked.")
            return None
        return Listing(item['name'], retailer_of(url), name, url, price, raw, not oos)
