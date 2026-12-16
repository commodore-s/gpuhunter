"""Card parsing and stock logic, fed with the plain data READ_CARDS_JS returns."""
import unittest
from unittest import mock

import scrapers
from scrapers import BrowserScraper, _is_out_of_stock, item_url, launch_options

SEARCH_URL = 'https://shop.test/search?q=x'
RESULTS_CFG = {'name': 'shop', 'result_price_selector': '.price', 'in_stock_text': ['add to cart'],
               'availability_text': ['sold out', 'coming soon'], 'retries': 2}
ITEM = {'name': 'GPU', 'query': 'rtx 5070 ti', 'include': ['5070 ti'], 'exclude': ['laptop']}


def card(name, href='/p/1', prices=('$999.99',), text='Add to Cart'):
    return {'href': href, 'name': name, 'prices': list(prices), 'text': f'{name}\n{text}'}


class ReadCards(unittest.TestCase):
    def read(self, cards, cfg=RESULTS_CFG, item=ITEM):
        return BrowserScraper()._read_cards(cards, SEARCH_URL, cfg, item)

    def test_in_stock_card(self):
        found, skipped, unknown = self.read([card('RTX 5070 Ti OC')])
        self.assertEqual((len(found), skipped, unknown), (1, 0, 0))
        l = found[0]
        self.assertEqual((l.price, l.in_stock, l.url, l.retailer), (999.99, True, 'https://shop.test/p/1', 'shop.test'))

    def test_sold_out_with_price(self):
        found, _, _ = self.read([card('RTX 5070 Ti', text='Sold Out')])
        self.assertFalse(found[0].in_stock)

    def test_no_add_to_cart_means_out(self):
        # e.g. Best Buy's "Unavailable nearby" - not in the explicit list, but no buy button.
        found, _, _ = self.read([card('RTX 5070 Ti', text='Unavailable nearby')])
        self.assertFalse(found[0].in_stock)

    def test_sold_out_without_price_is_still_recorded(self):
        found, _, unknown = self.read([card('RTX 5070 Ti', prices=(), text='Sold Out')])
        self.assertEqual((len(found), unknown), (1, 0))
        self.assertIsNone(found[0].price)

    def test_unloaded_card_is_unknown_not_out(self):
        # No price and no "sold out": logging it OUT would fire a false restock alert later.
        found, _, unknown = self.read([card('RTX 5070 Ti', prices=('',), text='')])
        self.assertEqual((found, unknown), ([], 1))

    def test_placeholder_without_link_counts_as_unknown(self):
        found, _, unknown = self.read([card('', href=None, prices=(), text='')])
        self.assertEqual((found, unknown), ([], 1))

    def test_filters_and_duplicates(self):
        cards = [card('RTX 5070 Ti'), card('RTX 5070 Ti', href='/p/1?utm_source=a'),
                 card('Laptop RTX 5070 Ti', href='/p/2'), card('RTX 5060', href='/p/3')]
        found, skipped, _ = self.read(cards)
        self.assertEqual((len(found), skipped), (1, 2))

    def test_first_nonempty_price_used(self):
        found, _, _ = self.read([card('RTX 5070 Ti', prices=('', 'Was', '$1,234.50'))])
        self.assertEqual(found[0].price, 1234.5)

    def test_max_items(self):
        cards = [card('RTX 5070 Ti', href=f'/p/{i}') for i in range(20)]
        found, _, _ = self.read(cards, item={**ITEM, 'max_items': 4})
        self.assertEqual(len(found), 4)

    def test_structured_stock_flag_wins(self):
        # Newegg page data: the store's own flag, even with no stock wording at all.
        cards = [{**card('RTX 5070 Ti', href='/p/1', text=''), 'in_stock': False},
                 {**card('RTX 5070 Ti', href='/p/2', text='Sold Out'), 'in_stock': True}]
        found, _, unknown = self.read(cards)
        self.assertEqual([(l.in_stock, l.price) for l in found], [(False, 999.99), (True, 999.99)])
        self.assertEqual(unknown, 0)

    def test_structured_card_without_price_is_recorded(self):
        found, _, unknown = self.read([{**card('RTX 5070 Ti', prices=(), text=''), 'in_stock': False}])
        self.assertEqual((len(found), unknown, found[0].price), (1, 0, None))

    def test_store_not_new_flag_respected_when_new_only(self):
        # Walmart's isPreowned: a "Restored" item whose title may not say so.
        cards = [{**card('RTX 5070 Ti', href='/p/1'), 'in_stock': True, 'not_new': True},
                 {**card('RTX 5070 Ti', href='/p/2'), 'in_stock': True}]
        s = BrowserScraper()
        found, skipped, _ = s._read_cards(cards, SEARCH_URL, RESULTS_CFG, {**ITEM, 'new_only': True})
        self.assertEqual(([l.url for l in found], skipped), (['https://shop.test/p/2'], 1))
        self.assertEqual(s.skipped_not_new, {'https://shop.test/p/1'})  # so a saved copy can be dropped
        kept = self.read(cards)[0]  # option off: both kept, flag carried on the listing
        self.assertEqual([l.not_new for l in kept], [True, False])

    def test_card_identified_by_attribute(self):
        # NVIDIA cards have no link: listing page + product ID, stable across checks.
        c = {**card('RTX 5070 Ti', href=None, text='Out of Stock'), 'id': '197105878044'}
        found, _, _ = self.read([c, {**c}])  # same product twice -> one listing
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].url, 'https://shop.test/search?q=x&item=197105878044')
        self.assertFalse(found[0].in_stock)

    def test_product_page_mode_returns_urls(self):
        cfg = {'name': 'shop', 'price_selector': '.price'}
        found, _, _ = self.read([card('RTX 5070 Ti', href='/p/9?ref=x')], cfg=cfg)
        self.assertEqual(found, [('https://shop.test/p/9', 'RTX 5070 Ti')])


class Retries(unittest.TestCase):
    def run_loads(self, loads):
        s = BrowserScraper()
        calls = iter(loads)
        s._load_results = lambda url, cfg: next(calls)
        with mock.patch.object(scrapers, 'polite_pause'), mock.patch.object(scrapers, 'log'):
            listings, _ = s._search_results_only(SEARCH_URL, RESULTS_CFG, ITEM)
        return listings, len(loads) - len(list(calls))

    def test_reload_merges_newly_loaded_cards(self):
        unloaded = card('RTX 5070 Ti', href='/p/2', prices=('',), text='')
        loads = [[card('RTX 5070 Ti'), unloaded], [card('RTX 5070 Ti'), card('RTX 5070 Ti', href='/p/2')]]
        listings, used = self.run_loads(loads)
        self.assertEqual((len(listings), used), (2, 2))

    def test_stops_when_a_reload_adds_nothing(self):
        same = [card('RTX 5070 Ti'), card('RTX 5070 Ti', href='/p/2', prices=('',), text='')]
        listings, used = self.run_loads([same, same, same])
        self.assertEqual((len(listings), used), (1, 2))  # not all 3 loads


class StockText(unittest.TestCase):
    def test_explicit_out_beats_add_to_cart(self):
        # B&H shows "Add to Cart" on backordered items.
        cfg = {'in_stock_text': ['add to cart'], 'availability_text': ['backordered']}
        self.assertTrue(_is_out_of_stock('Backordered\nAdd to Cart', cfg))

    def test_without_positive_phrase_only_explicit_counts(self):
        cfg = {'availability_text': ['out of stock']}
        self.assertFalse(_is_out_of_stock('Ships in 2 days', cfg))
        self.assertTrue(_is_out_of_stock('Currently OUT OF STOCK', cfg))


class Urls(unittest.TestCase):
    def test_search_url_is_encoded(self):
        self.assertEqual(item_url({'query': 'rtx 5070 ti'}, {'name': 's', 'search_url': 'https://s/?q={query}'}),
                         'https://s/?q=rtx+5070+ti')

    def test_item_url_override(self):
        item = {'query': 'x', 'urls': {'msi': 'https://msi/cat'}}
        self.assertEqual(item_url(item, {'name': 'msi'}), 'https://msi/cat')
        self.assertIsNone(item_url({'query': 'x'}, {'name': 'msi'}))


class BlockDetection(unittest.TestCase):
    def test_titles(self):
        for title in ('Access Denied', 'Just a moment...', 'Robot or human?'):
            self.assertTrue(scrapers._looks_blocked(title), title)
        self.assertFalse(scrapers._looks_blocked('rtx 5070 ti | Newegg.com'))

    def test_browser_blocks_images_and_ad_hosts_only(self):
        args = scrapers.browser_args()
        self.assertIn('--blink-settings=imagesEnabled=false', args)
        rules = next(a for a in args if a.startswith('--host-resolver-rules='))
        self.assertIn('MAP *.doubleclick.net ~NOTFOUND', rules)
        for store in ('bestbuy.com', 'newegg.com', 'walmart.com', 'amazon.com', 'bhphotovideo.com',
                      'nvidia.com', 'msi.com', 'asus.com', 'bbystatic.com', 'walmartimages.com'):
            self.assertNotIn(f'MAP {store} ', rules)
            self.assertNotIn(f'MAP *.{store} ', rules)

    def test_min_price_drops_accessories_before_the_limit(self):
        cards = [card('RTX 5070 Ti bracket', href='/p/1', prices=('$29.99',))] + \
                [card('RTX 5070 Ti', href=f'/p/{i}') for i in range(2, 5)]
        found, skipped, _ = BrowserScraper()._read_cards(
            cards, SEARCH_URL, RESULTS_CFG, {**ITEM, 'min_price': 300, 'max_items': 3})
        self.assertEqual((len(found), skipped), (3, 1))

    def test_every_extractor_is_a_function(self):
        for name, js in scrapers.EXTRACTORS.items():
            self.assertTrue(js.strip().startswith('()'), name)


class BrowserSetting(unittest.TestCase):
    def test_choices(self):
        self.assertEqual(launch_options('auto'), {'channel': 'chromium'})
        self.assertEqual(launch_options('Edge'), {'channel': 'msedge'})
        self.assertEqual(launch_options('chrome'), {'channel': 'chrome'})

    def test_bad_path(self):
        with self.assertRaises(scrapers.BrowserNotFound):
            launch_options(r'C:\nope\browser.exe')


if __name__ == '__main__':
    unittest.main()
