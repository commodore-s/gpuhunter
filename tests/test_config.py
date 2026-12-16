"""The default config.json that ships inside the exe must be usable as-is."""
import json
import unittest
from pathlib import Path

import monitor

CONFIG = json.loads((Path(__file__).resolve().parent.parent / 'config.json').read_text(encoding='utf-8-sig'))


class ShippedConfig(unittest.TestCase):
    def test_sections(self):
        for key in ('settings', 'retailers', 'watchlist'):
            self.assertIn(key, CONFIG)

    def test_interval_sane(self):
        self.assertGreaterEqual(monitor.interval_minutes(CONFIG['settings']), monitor.MIN_INTERVAL_MINUTES)

    def test_no_webhook_shipped(self):
        # A webhook URL is a secret: it must never be baked into the distributed exe.
        self.assertFalse(CONFIG['settings'].get('discord_webhook_url'))

    def test_enabled_stores_complete(self):
        for r in monitor.enabled(CONFIG['retailers']):
            with self.subTest(store=r['name']):
                self.assertEqual(monitor.validate_retailer(r), [])
                if r.get('search_url'):
                    self.assertIn('{query}', r['search_url'])
                if not r.get('result_price_selector'):
                    self.assertTrue(r.get('price_selector'), 'product-page mode needs price_selector')

    def test_unique_names(self):
        for section in ('retailers', 'watchlist'):
            names = [e['name'] for e in CONFIG[section]]
            self.assertEqual(len(names), len(set(names)), section)

    def test_every_enabled_item_reaches_a_store(self):
        stores = monitor.enabled(CONFIG['retailers'])
        for item in monitor.enabled(CONFIG['watchlist']):
            with self.subTest(item=item['name']):
                self.assertTrue(item.get('query'))
                self.assertTrue(any(monitor.applies(item, r) for r in stores))


if __name__ == '__main__':
    unittest.main()
