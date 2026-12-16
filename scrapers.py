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
                    name_matches, parse_price, price_ok, retailer_of)

BROWSER_CHOICES = ['auto', 'edge', 'chrome']
DEFAULT_MAX_ITEMS = 10  # matching products kept per store, unless the item says otherwise

# Inside the packaged exe Playwright would look for Chromium in the exe's temporary
# unpack folder (new on every launch). Point it at the normal per-user location,
# %LOCALAPPDATA%\ms-playwright, so the one-time download is found on every run.
if getattr(sys, 'frozen', False) and not os.environ.get('PLAYWRIGHT_BROWSERS_PATH'):
    os.environ['PLAYWRIGHT_BROWSERS_PATH'] = os.path.join(
        os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'), 'ms-playwright')


class BrowserNotFound(Exception):
    pass


class BlockedOrChanged(Exception):
    """A store's results never appeared: blocked, or the page layout changed.
    `blocked` is True when the page was recognisably a bot check / denial."""

    def __init__(self, message, blocked=False):
        super().__init__(message)
        self.blocked = blocked


BLOCK_TITLES = ('access denied', 'just a moment', 'robot or human', 'are you a robot',
                'verify', 'attention required', 'captcha', 'blocked')
# A bot-check page that clears itself (e.g. a Cloudflare "Just a moment...") gets
# this long to turn into the real page before we give up on it.
BLOCK_GRACE_S = 8
# Ad and tracking networks, blocked like an ad blocker would: on Best Buy alone
# they're ~2 MB of scripts per page load and a lot of CPU, and none of them have
# anything to do with prices or stock.
SKIPPED_HOSTS = ('doubleclick.net', 'googlesyndication.com', 'googletagmanager.com',
                 'google-analytics.com', 'googleadservices.com', 'adtrafficquality.google',
                 'adsafeprotected.com', 'dv.tech', 'doubleverify.com', 'criteo.com', 'criteo.net',
                 'ensighten.com', 'openxcdn.net', 'openx.net', 'analytics.yahoo.com',
                 'facebook.net', 'facebook.com', 'bing.com', 'clarity.ms', 'hotjar.com',
                 'amazon-adsystem.com', 'adnxs.com', 'taboola.com', 'pinterest.com', 'tiktok.com')


PROFILE_CACHE_MB = 50    # download-cache cap for the saved browser profile (~35 MB used by 8 stores)
VERSION_FILE = 'gpuhunter-browser-version.txt'
CONTEXT_OPTIONS = {'viewport': {'width': 1920, 'height': 1080}, 'locale': 'en-US'}


def browser_args():
    """Chromium switches. Blocking is done here rather than by intercepting
    requests, because Playwright turns the HTTP cache off when it intercepts.
    Images aren't loaded (prices and stock never depend on them, and they're most
    of a page's weight); ad/tracker hosts resolve to nothing."""
    rules = ', '.join(f'MAP {h} ~NOTFOUND, MAP *.{h} ~NOTFOUND' for h in SKIPPED_HOSTS)
    return ['--blink-settings=imagesEnabled=false', f'--host-resolver-rules={rules}']


def _user_agent(major):
    # The real one says "HeadlessChrome", which every bot check looks for.
    return ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36")


def _looks_blocked(title):
    return any(t in title.lower() for t in BLOCK_TITLES)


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


def max_items(item, retailer_cfg):
    """How many matching products to keep per store for this item."""
    return item.get('max_items') or retailer_cfg.get('max_items') or DEFAULT_MAX_ITEMS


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
  // Stores whose cards have no product link (NVIDIA) identify products by an attribute.
  let id = null;
  if (cfg.idAttr) {
    const holder = card.matches(`[${cfg.idAttr}]`) ? card : card.querySelector(`[${cfg.idAttr}]`);
    id = holder ? holder.getAttribute(cfg.idAttr) : null;
  }
  return {
    href: link ? link.getAttribute('href') : null,
    id,
    name,
    prices: cfg.price ? [...card.querySelectorAll(cfg.price)].map(e => e.innerText || '') : [],
    text: card.innerText || '',
  };
})
"""

# Newegg embeds the search results as data (window.__initialState__.Products) and
# renders the page from it: exact price, a real in-stock flag and a stable item
# number, with no visual text to interpret. Each product's link is taken from the
# rendered card for the same item number.
NEWEGG_STATE_JS = r"""
() => {
  const state = window.__initialState__;
  if (!state || !Array.isArray(state.Products)) return null;
  const links = [...document.querySelectorAll('.goods-container a.goods-title')].map(a => a.href);
  return state.Products.map(p => {
    const cell = p.ItemCell || {};
    const item = cell.Item || '';
    if (!item) return { href: null, name: '', prices: [], text: '' };  // ad slot, not a product
    const n82 = 'N82E168' + item.replace(/-/g, '');
    const href = links.find(h => h.includes('/p/' + n82) || h.includes('Item=' + item) || h.includes('/p/' + item))
      || (/^\d{2}-\d{3}-\d{3}$/.test(item) ? 'https://www.newegg.com/p/' + n82 : null);
    const price = cell.FinalPrice;
    // Condition isn't in the title: Newegg flags it. ProductType 1 = new,
    // 2 = refurbished ("Refreshed"), 3 = open box (IsRefurbished is false for those).
    const feature = cell.Feature || {};
    return {
      href,
      name: (cell.Description || {}).Title || '',
      prices: price ? ['$' + Number(price).toFixed(2)] : [],
      text: '',
      in_stock: cell.Instock === true,
      not_new: feature.IsRefurbished === true || [2, 3].includes(feature.ProductType),
    };
  });
}
"""

# Walmart's search page is a Next.js app: the results arrive as JSON in the
# __NEXT_DATA__ script. Only the first stack is the actual search results; later
# stacks are "Other options to consider" / "Highly rated" carousels. The data
# carries Walmart's own stock flag, so multi-seller cards don't need guessing.
WALMART_NEXT_JS = r"""
() => {
  const el = document.getElementById('__NEXT_DATA__');
  if (!el) return null;
  let stacks;
  try {
    stacks = JSON.parse(el.textContent).props.pageProps.initialData.searchResult.itemStacks;
  } catch (e) { return null; }
  if (!Array.isArray(stacks) || !stacks.length) return null;
  return (stacks[0].items || []).filter(p => p.__typename === 'Product').map(p => {
    const price = typeof p.price === 'number' ? p.price : null;
    const status = ((p.availabilityStatusV2 || {}).value || p.availabilityStatus || '').toUpperCase();
    return {
      href: p.canonicalUrl ? new URL(p.canonicalUrl, location.origin).href : null,
      id: p.usItemId || null,
      name: p.name || '',
      prices: price ? ['$' + price.toFixed(2)] : [],
      text: '',
      in_stock: !(p.isOutOfStock === true || status === 'OUT_OF_STOCK'),
      not_new: p.isPreowned === true,  // Walmart's own flag: "Restored", pre-owned
    };
  });
}
"""

EXTRACTORS = {'newegg_state': NEWEGG_STATE_JS, 'walmart_next': WALMART_NEXT_JS}

# Polled while a results page loads: 'ok' once a card exists, 'blocked' while the
# title is a bot check, else false (still loading).
PAGE_STATE_JS = r"""
(cfg) => {
  if (document.querySelector(cfg.item)) return 'ok';
  const t = (document.title || '').toLowerCase();
  return cfg.blocked.some(b => t.includes(b)) ? 'blocked' : false;
}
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
    """profile_dir: keep cookies and cache there between checks, like a normal
    browser (fewer bot checks, faster loads). None = a fresh browser each time."""

    def __init__(self, browser='auto', headless=True, profile_dir=None):
        self.browser_pref = browser
        self.headless = headless
        self.profile_dir = Path(profile_dir) if profile_dir else None
        self.last_unloaded = 0
        self.skipped_not_new = set()  # product URLs the last search skipped as not new
        self.browser = self.context = None

    def __enter__(self):
        opts = launch_options(self.browser_pref)
        self._pw = sync_playwright().start()
        if opts.get('channel') == 'chromium' and not Path(self._pw.chromium.executable_path).is_file():
            self._pw.stop()
            log("Downloading Playwright's Chromium (one-time, ~150 MB)...")
            if not install_chromium() or not chromium_installed():
                raise BrowserNotFound("Couldn't download Chromium - check the internet connection.")
            self._pw = sync_playwright().start()
        # channel='chromium' = the full browser in new headless mode, not the
        # stripped headless shell that bot protection spots straight away.
        opts = {**opts, 'headless': self.headless, 'args': browser_args()}
        try:
            if self.profile_dir:
                try:
                    self.context = self._open_profile(opts)
                except PlaywrightError as e:
                    # Usually: another copy of the app is using the profile right now.
                    log(f"[?] Couldn't open the saved browser profile ({str(e).splitlines()[0][:120]}); "
                        "using a fresh browser for this check")
            if self.context is None:
                self.browser = self._pw.chromium.launch(**opts)
                self.context = self.browser.new_context(
                    user_agent=_user_agent(self.browser.version.split('.')[0]), **CONTEXT_OPTIONS)
            self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        except PlaywrightError as e:
            self._pw.stop()
            raise BrowserNotFound(f"Couldn't start the browser ({self.browser_pref}): "
                                  f"{str(e).splitlines()[0]}") from e
        return self

    def _open_profile(self, opts):
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        # The user agent has to be set at launch, before the version can be asked;
        # it's remembered from the last run (a throwaway launch the first time).
        version_file = self.profile_dir / VERSION_FILE
        major = version_file.read_text().strip() if version_file.exists() else ''
        if not major.isdigit():
            probe = self._pw.chromium.launch(**{**opts, 'headless': True})
            major = probe.version.split('.')[0]
            probe.close()
            version_file.write_text(major)
        context = self._pw.chromium.launch_persistent_context(
            str(self.profile_dir), user_agent=_user_agent(major), **CONTEXT_OPTIONS,
            **{**opts, 'args': opts['args'] + [f'--disk-cache-size={PROFILE_CACHE_MB * 1024 * 1024}']})
        try:  # browser updated since? Note the new version for next time.
            page = context.pages[0] if context.pages else context.new_page()
            product = context.new_cdp_session(page).send('Browser.getVersion')['product']
            actual = product.split('/')[-1].split('.')[0]
            if actual.isdigit() and actual != major:
                version_file.write_text(actual)
        except Exception:
            pass
        return context

    def __exit__(self, *exc):
        try:
            self.context.close()
            if self.browser:
                self.browser.close()
        except Exception:
            pass
        self._pw.stop()

    def recover(self):
        """Fresh tab after an unexpected error (crashed or closed page), so one bad
        page doesn't fail every search after it."""
        try:
            self.page.close()
        except PlaywrightError:
            pass
        self.page = self.context.new_page()

    def search(self, retailer_cfg, item):
        """Search one retailer for one watchlist item. Returns (listings, result_count).

        result_count is how many result cards the page had at all (before
        filtering) - 0 usually means a stale selector or a bot block.
        """
        url = item_url(item, retailer_cfg)
        self.last_unloaded = 0
        self.skipped_not_new = set()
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
        limit = max_items(item, retailer_cfg)
        merged, card_count, skipped, unknown = {}, 0, 0, 0
        attempts = 1 + retailer_cfg.get('retries', 0)
        attempt = 0
        for attempt in range(attempts):
            if attempt:
                polite_pause()
            cards = self._load_results(url, retailer_cfg)
            card_count = max(card_count, len(cards))
            found, skipped, unknown = self._read_cards(cards, url, retailer_cfg, item)
            gained = 0
            for l in found:
                prev = merged.get(l.url)
                # A priced reading beats a no-price "sold out" one.
                if prev is None or (prev.price is None and l.price is not None):
                    merged[l.url] = l
                    gained += 1
            # Done when everything loaded, or when a reload filled in nothing new:
            # then the store is withholding those cards and more reloads won't help.
            if not unknown or (attempt and not gained):
                break
        listings = list(merged.values())[:limit]
        self.last_unloaded = unknown  # shown as "partly blocked" on the Stores tab
        note = f", {unknown} with no readable price" if unknown else ''
        tries = f" after {attempt + 1} loads" if attempt else ''
        log(f"    {card_count} results, {len(listings)} matched{tries} "
            f"({skipped} filtered out by include/exclude{note})")
        return listings, card_count

    def _load_results(self, url, retailer_cfg):
        page = self.page
        page.goto(url, timeout=60000, wait_until='domcontentloaded')
        self._wait_for_cards(retailer_cfg)
        if retailer_cfg.get('settle_ms'):
            # JS-heavy pages render the card shells first and fill prices in after.
            page.wait_for_timeout(retailer_cfg['settle_ms'])
        if retailer_cfg.get('scroll'):
            # Lazy-loaded grids only fill in cards that have been scrolled into view.
            for _ in range(8):
                page.mouse.wheel(0, 1200)
                page.wait_for_timeout(700)
            self._wait_until_stable(retailer_cfg)
        extractor = retailer_cfg.get('extractor')
        if extractor:
            cards = page.evaluate(EXTRACTORS[extractor])
            if cards is not None:
                return cards
            # Page data missing (site redesign?): reading the visible cards still works.
            log(f"    [?] {retailer_cfg['name']}: page data for '{extractor}' not found; "
                "reading the visible cards instead")
        return page.evaluate(READ_CARDS_JS, {
            'item': retailer_cfg['item_selector'],
            'link': retailer_cfg.get('link_selector', 'a[href]'),
            'name': retailer_cfg.get('name_selector'),
            'price': retailer_cfg.get('result_price_selector'),
            'idAttr': retailer_cfg.get('id_attribute'),
        })

    def _wait_for_cards(self, retailer_cfg):
        """Wait until a result card exists (attached: the first may be a hidden
        carousel/sponsored card yet still valid). A bot-check page fails fast,
        after a short grace period, instead of running out the whole wait."""
        page = self.page
        wait_ms = retailer_cfg.get('wait_ms', 15000)
        deadline = time.monotonic() + wait_ms / 1000
        cfg = {'item': retailer_cfg['item_selector'], 'blocked': list(BLOCK_TITLES)}
        blocked_since = None
        while True:
            try:
                status = page.evaluate(PAGE_STATE_JS, cfg)
            except PlaywrightError:
                status = False  # mid-navigation (e.g. a challenge redirecting)
            if status == 'ok':
                return
            now = time.monotonic()
            if status == 'blocked':
                blocked_since = blocked_since or now
            else:
                blocked_since = None
            if (blocked_since and now - blocked_since >= BLOCK_GRACE_S) or now >= deadline:
                break
            page.wait_for_timeout(400)
        # Say what the page showed instead: "Access Denied" / a bot check / an
        # empty search reads very differently from a bare timeout.
        try:
            title = clean_text(page.title())[:80]
        except PlaywrightError:
            title = ''
        blocked = _looks_blocked(title)
        waited = f"{BLOCK_GRACE_S}s" if blocked_since else f"{wait_ms // 1000}s"
        raise BlockedOrChanged(
            f"no results after {waited} - page title: '{title or 'blank'}'"
            + (" (the store is blocking automated browsers)" if blocked else ""), blocked=blocked)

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
        limit = max_items(item, retailer_cfg)
        retrying = retailer_cfg.get('retries', 0) > 0
        seen, found, skipped, unknown = set(), [], 0, 0

        for card in cards:
            href = card.get('href')
            if (not href or href.startswith(('#', 'javascript:'))) and card.get('id'):
                # No product link on the card: the listing page plus the product's ID
                # is a stable key, and opens the right page from an alert.
                href = f"{url}{'&' if '?' in url else '?'}item={quote_plus(card['id'])}"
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
            if item.get('new_only') and card.get('not_new'):
                # Refurbished / open box per the store's own data: noted so a copy saved
                # before "New only" was ticked is dropped from the dashboard too.
                self.skipped_not_new.add(product_url)
                skipped += 1
                continue

            if 'prices' in card and not price_ok(_first_price(card['prices'])[1], item):
                skipped += 1  # under the item's minimum price: an accessory, not the product
                continue
            if 'in_stock' in card:
                # Structured page data: the store's own stock flag, nothing to guess.
                raw, price = _first_price(card.get('prices', []))
                found.append(Listing(item['name'], retailer_of(product_url), name,
                                     product_url, price, raw, bool(card['in_stock']),
                                     not_new=bool(card.get('not_new'))))
            elif result_price_mode:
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
            if len(found) >= limit:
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
