"""A whole check pass, with the browser and Discord faked and files in a temp folder."""
import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import monitor
import storage
from alerts import Notifier
from common import Listing

STORE = {'name': 'shop', 'search_url': 'https://shop.test/?q={query}', 'item_selector': '.card',
         'result_price_selector': '.price'}
ITEM = {'name': 'GPU', 'query': 'gpu'}


class FakeScraper:
    """Stands in for BrowserScraper; `results` maps store name -> listings or an exception."""
    results = {}

    def __init__(self, browser='auto', headless=True):
        self.last_unloaded = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def search(self, retailer_cfg, item):
        result = self.results[retailer_cfg['name']]
        if isinstance(result, Exception):
            raise result
        return list(result), len(result)


def gpu(price, in_stock, url='https://shop.test/p/1'):
    return Listing('GPU', 'shop.test', 'Some GPU', url, price, f'${price}', in_stock)


class RunOnce(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for name, value in (('LOG_FILE', self.dir / 'history.csv'), ('STATE_FILE', self.dir / 'state.json')):
            patcher = mock.patch.object(storage, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for patcher in (mock.patch('scrapers.BrowserScraper', FakeScraper),
                        mock.patch.object(monitor.time, 'sleep')):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.sent = []
        self.notifier = Notifier(None, on_alert=lambda l, k, r: self.sent.append(k),
                                 on_notice=self.sent.append)

    def run_pass(self, results, stores=(STORE,), threshold=2):
        FakeScraper.results = results
        config = {'settings': {'health_alert_after': threshold}, 'retailers': list(stores), 'watchlist': [ITEM]}
        state = storage.load_state()
        summary = monitor.run_once(config, state, self.notifier)
        return summary, state

    def test_filters_edited_during_pass_apply_before_alerting(self):
        # Pass 1 (no filter yet) saves a listing; then "Must contain" is set mid-pass.
        self.run_pass({'shop': [gpu(999, False)]})
        FakeScraper.results = {'shop': [gpu(999, True)]}
        config = {'settings': {}, 'retailers': [STORE], 'watchlist': [ITEM]}
        state = storage.load_state()
        edited = [{**ITEM, 'include': ['5080']}]
        summary = monitor.run_once(config, state, self.notifier, latest_watchlist=lambda: edited)
        self.assertEqual(summary['alerts'], [])
        self.assertEqual(summary['listings'], [])
        self.assertEqual(state['listings'], {})  # stale dashboard entry removed too

    def test_restock_alerts_once(self):
        self.run_pass({'shop': [gpu(999, False)]})
        self.assertEqual(self.sent, [])
        summary, state = self.run_pass({'shop': [gpu(999, True)]})
        self.assertEqual([k for _, k, _ in summary['alerts']], ['restock'])
        self.run_pass({'shop': [gpu(999, True)]})
        self.assertEqual(self.sent, ['restock'])  # not repeated on the next pass
        self.assertEqual(len(state['alert_history']), 1)

    def test_csv_and_state_written(self):
        self.run_pass({'shop': [gpu(1099.5, True), gpu(None, False, url='https://shop.test/p/2')]})
        with open(storage.LOG_FILE, encoding='utf-8-sig', newline='') as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[0], storage.CSV_HEADER)
        self.assertEqual([r[5] for r in rows[1:]], ['1099.50', ''])
        state = json.loads(storage.STATE_FILE.read_text(encoding='utf-8'))
        self.assertEqual(len(state['listings']), 2)
        self.assertIn('last_pass', state)

    def test_broken_store_warns_after_threshold_then_recovers(self):
        broken = {'shop': RuntimeError('Timeout 15000ms exceeded')}
        self.run_pass(broken)
        self.assertEqual(self.sent, [])
        _, state = self.run_pass(broken)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('no results for 2 checks', self.sent[0])
        self.assertEqual(state['health']['shop / GPU']['last_error'], 'Timeout 15000ms exceeded')
        self.run_pass(broken)
        self.assertEqual(len(self.sent), 1)  # warned once, not every pass
        self.run_pass({'shop': [gpu(999, False)]})
        self.assertIn('working again', self.sent[-1])

    def test_one_store_failing_does_not_stop_others(self):
        other = {**STORE, 'name': 'other'}
        summary, _ = self.run_pass({'shop': RuntimeError('boom'), 'other': [gpu(5, True)]},
                                   stores=(STORE, other))
        self.assertEqual(len(summary['listings']), 1)

    def test_disabled_and_incomplete_stores_skipped(self):
        stores = (STORE, {**STORE, 'name': 'off', 'enabled': False},
                  {'name': 'broken', 'search_url': 'x'})  # no selectors
        summary, _ = self.run_pass({'shop': [gpu(5, True)]}, stores=stores)
        self.assertEqual(len(summary['listings']), 1)

    def test_store_without_search_needs_item_url(self):
        msi = {**STORE, 'name': 'msi', 'search_url': None}
        self.assertFalse(monitor.applies(ITEM, msi))
        self.assertTrue(monitor.applies({**ITEM, 'urls': {'msi': 'https://msi/cat'}}, msi))
        self.assertFalse(monitor.applies({**ITEM, 'retailers': ['shop']}, STORE | {'name': 'x'}))

    def test_unknown_extractor_rejected(self):
        self.assertEqual(monitor.validate_retailer({**STORE, 'extractor': 'newegg_state'}), [])
        self.assertTrue(monitor.validate_retailer({**STORE, 'extractor': 'typo'}))

    def test_interval_floor(self):
        self.assertEqual(monitor.interval_minutes({'check_interval_minutes': 0.5}),
                         monitor.MIN_INTERVAL_MINUTES)
        self.assertEqual(monitor.interval_minutes({'check_interval_minutes': 120}), 120)
        self.assertEqual(monitor.interval_minutes({}), 0)


if __name__ == '__main__':
    unittest.main()
