"""Alert rules and Discord delivery."""
import json
import time
import urllib.error
import urllib.request

from common import log

DISCORD_EMBEDS_PER_MESSAGE = 10  # Discord's hard limit
COLOR = {'restock': 0x2ECC71, 'under_max': 0x3498DB, 'drop': 0xF1C40F, 'warn': 0xE67E22}


def evaluate(listing, prev, item, settings):
    """Decide whether this listing deserves an alert, comparing with last run.

    Every rule fires on a *transition*, so a deal is announced once, not every
    30 minutes. Returns (kind, reason) or None.
    """
    max_price = item.get('max_price')
    drop_pct = item.get('alert_drop_percent', settings.get('alert_drop_percent', 5))

    def qualifies(price, in_stock):
        return in_stock and price is not None and (max_price is None or price <= max_price)

    if not qualifies(listing.price, listing.in_stock):
        return None

    if prev is None:
        # First time we've seen it. Without a target price "in stock" alone isn't news.
        if max_price is not None:
            return 'under_max', f"At or under your ${max_price:,.0f} target"
        return None

    prev_price, prev_stock = prev.get('price'), prev.get('in_stock')
    if not prev_stock:
        return 'restock', "Back in stock"
    if max_price is not None and not qualifies(prev_price, prev_stock):
        return 'under_max', f"Dropped under your ${max_price:,.0f} target (was ${prev_price:,.2f})"
    if prev_price and listing.price <= prev_price * (1 - drop_pct / 100):
        pct = (prev_price - listing.price) / prev_price * 100
        return 'drop', f"Price down {pct:.0f}% (was ${prev_price:,.2f})"
    return None


def _embed(listing, kind, reason):
    price = f"${listing.price:,.2f}" if listing.price is not None else 'n/a'
    embed = {
        'title': listing.name[:250],
        'url': listing.url,
        'color': COLOR.get(kind, 0x95A5A6),
        'description': f"**{reason}**",
        'fields': [
            {'name': 'Price', 'value': price, 'inline': True},
            {'name': 'Retailer', 'value': listing.retailer, 'inline': True},
            {'name': 'Watching', 'value': listing.item, 'inline': True},
        ],
    }
    return embed


def _post(webhook_url, payload):
    data = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(webhook_url, data=data, headers={
        'Content-Type': 'application/json',
        # Discord's edge rejects urllib's default "Python-urllib" user agent.
        'User-Agent': 'gpuhunter-monitor/1.0',
    })
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=15):
                return True
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:  # rate limited: wait as told, then retry
                retry = json.loads(e.read() or b'{}').get('retry_after', 2)
                time.sleep(float(retry) + 0.5)
                continue
            log(f"[!] Discord webhook failed: HTTP {e.code} {e.read()[:200]!r}")
            return False
        except urllib.error.URLError as e:
            log(f"[!] Discord webhook failed: {e.reason}")
            return False
    return False


class Notifier:
    """Sends to Discord when a webhook URL is set; always logs. `on_alert` /
    `on_notice` let the desktop app show alerts too (called from the worker thread)."""

    def __init__(self, webhook_url, on_alert=None, on_notice=None):
        self.webhook_url = (webhook_url or '').strip() or None
        self.on_alert = on_alert
        self.on_notice = on_notice

    def deals(self, alerts):
        """alerts: list of (listing, kind, reason). Returns True if Discord accepted them."""
        for listing, kind, reason in alerts:
            price = f"${listing.price:,.2f}" if listing.price is not None else 'n/a'
            log(f"[ALERT] {reason}: {listing.name[:60]} @ {listing.retailer} {price}")
            if self.on_alert:
                self.on_alert(listing, kind, reason)
        if not self.webhook_url or not alerts:
            return False
        embeds = [_embed(*a) for a in alerts]
        ok = True
        for i in range(0, len(embeds), DISCORD_EMBEDS_PER_MESSAGE):
            ok &= _post(self.webhook_url, {'embeds': embeds[i:i + DISCORD_EMBEDS_PER_MESSAGE]})
        return ok

    def text(self, message):
        log(f"[NOTICE] {message}")
        if self.on_notice:
            self.on_notice(message)
        if self.webhook_url:
            _post(self.webhook_url, {'content': message[:1900]})
