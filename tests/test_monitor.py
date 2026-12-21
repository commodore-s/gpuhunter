"""A whole check pass, with the browser and Discord faked and files in a temp folder."""
import csv
import json
import signal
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
    calls = []
    recovered = 0

    def __init__(self, browser='auto', headless=True, profile_dir=None):
        self.last_unloaded = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def recover(self):
        FakeScraper.recovered += 1

    skip_not_new = set()

    def search(self, retailer_cfg, item):
        FakeScraper.calls.append((retailer_cfg['name'], item['name']))
        self.skipped_not_new = set(self.skip_not_new)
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

    def run_pass(self, results, stores=(STORE,), threshold=2, items=(ITEM,), settings=None):
        FakeScraper.results, FakeScraper.calls, FakeScraper.recovered = results, [], 0
        config = {'settings': {'health_alert_after': threshold, **(settings or {})},
                  'retailers': list(stores), 'watchlist': list(items)}
        state = storage.load_state()
        summary = monitor.run_once(config, state, self.notifier)
        return summary, state

    def csv_rows(self):
        with open(storage.LOG_FILE, encoding='utf-8-sig', newline='') as f:
            return list(csv.reader(f))[1:]

    def test_same_store_never_searched_back_to_back(self):
        other = {**STORE, 'name': 'other'}
        self.run_pass({'shop': [], 'other': []}, stores=(STORE, other),
                      items=(ITEM, {'name': 'GPU2', 'query': 'gpu2'}))
        self.assertEqual(FakeScraper.calls, [('shop', 'GPU'), ('other', 'GPU'),
                                             ('shop', 'GPU2'), ('other', 'GPU2')])
        storage.save_state(storage.load_state() | {'pass_count': 1})
        self.run_pass({'shop': [], 'other': []}, stores=(STORE, other),
                      items=(ITEM, {'name': 'GPU2', 'query': 'gpu2'}))
        self.assertEqual(FakeScraper.calls[0], ('shop', 'GPU2'))  # next pass starts with the other item

    def test_blocked_store_skipped_for_rest_of_pass(self):
        from scrapers import BlockedOrChanged
        items = (ITEM, {'name': 'GPU2', 'query': 'gpu2'})
        self.run_pass({'shop': BlockedOrChanged('Access Denied', blocked=True)}, items=items)
        self.assertEqual(FakeScraper.calls, [('shop', 'GPU')])
        self.assertEqual(FakeScraper.recovered, 0)
        # A layout change (not a block) still lets the next item try.
        self.run_pass({'shop': BlockedOrChanged('no results', blocked=False)}, items=items)
        self.assertEqual(len(FakeScraper.calls), 2)

    def test_unexpected_error_reopens_tab(self):
        self.run_pass({'shop': RuntimeError('Target crashed')})
        self.assertEqual(FakeScraper.recovered, 1)

    def test_csv_logs_changes_and_snapshots_only(self):
        self.run_pass({'shop': [gpu(999, True)]})
        self.run_pass({'shop': [gpu(999, True)]})          # unchanged: no row
        self.assertEqual(len(self.csv_rows()), 1)
        self.run_pass({'shop': [gpu(949, True)]})          # price changed: row
        self.run_pass({'shop': [gpu(949, False)]})         # stock changed: row
        self.assertEqual([r[5] for r in self.csv_rows()], ['999.00', '949.00', '949.00'])
        self.run_pass({'shop': [gpu(949, False)]}, settings={'history_snapshot_hours': 0})
        self.assertEqual(len(self.csv_rows()), 4)          # 0 = every check

    def test_listings_unseen_for_a_week_are_dropped(self):
        storage.save_state({'listings': {'GPU|old': {'item': 'GPU', 'name': 'Some GPU', 'url': 'old',
                                                     'last_seen': '2020-01-01 00:00:00'}}})
        _, state = self.run_pass({'shop': [gpu(999, True)]})
        self.assertEqual(list(state['listings']), ['GPU|https://shop.test/p/1'])

    def test_undelivered_discord_messages_retried_next_pass(self):
        attempts = []
        with mock.patch('alerts._post', lambda url, payload: attempts.append(payload) and None):
            self.notifier = Notifier('https://discord.test/hook')
            config = {'settings': {}, 'retailers': [STORE], 'watchlist': [{**ITEM, 'max_price': 1000}]}
            FakeScraper.results = {'shop': [gpu(999, True)]}
            state = storage.load_state()
            monitor.run_once(config, state, self.notifier)
            self.assertEqual(len(state['outbox']), 1)
        with mock.patch('alerts._post', return_value=True) as post:
            self.notifier = Notifier('https://discord.test/hook')
            state = storage.load_state()
            monitor.run_once(config, state, self.notifier)
            post.assert_called_once()  # the old alert, and no new one (already announced)
            self.assertNotIn('outbox', state)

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

    def test_store_interval(self):
        slow = {**STORE, 'name': 'slow', 'interval_minutes': 20}
        self.run_pass({'shop': [], 'slow': []}, stores=(STORE, slow))
        self.assertEqual([c[0] for c in FakeScraper.calls], ['shop', 'slow'])
        self.run_pass({'shop': [], 'slow': []}, stores=(STORE, slow))
        self.assertEqual([c[0] for c in FakeScraper.calls], ['shop'])  # slow isn't due yet
        state = storage.load_state()
        state['store_runs']['slow'] = '2020-01-01 00:00:00'
        storage.save_state(state)
        self.run_pass({'shop': [], 'slow': []}, stores=(STORE, slow))
        self.assertIn('slow', [c[0] for c in FakeScraper.calls])

    def test_check_now_ignores_store_interval(self):
        slow = {**STORE, 'name': 'slow', 'interval_minutes': 20}
        self.run_pass({'slow': []}, stores=(slow,))
        FakeScraper.calls = []
        config = {'settings': {}, 'retailers': [slow], 'watchlist': [ITEM]}
        monitor.run_once(config, storage.load_state(), self.notifier, force=True)
        self.assertEqual(len(FakeScraper.calls), 1)

    def test_alert_only_from_chosen_stores(self):
        other = {**STORE, 'name': 'other'}
        item = {**ITEM, 'max_price': 1000, 'alert_stores': ['other']}
        summary, state = self.run_pass({'shop': [gpu(999, True)],
                                        'other': [gpu(998, True, url='https://other.test/p/1')]},
                                       stores=(STORE, other), items=(item,))
        self.assertEqual([a[0].url for a in summary['alerts']], ['https://other.test/p/1'])
        self.assertEqual(len(state['listings']), 2)  # both still tracked

    def test_min_price_drops_listing(self):
        summary, state = self.run_pass({'shop': [gpu(25, True)]}, items=({**ITEM, 'min_price': 300},))
        self.assertEqual((summary['listings'], state['listings']), ([], {}))

    def test_stale_is_per_store_search(self):
        _, state = self.run_pass({'shop': [gpu(999, True)]})
        entry = state['listings']['GPU|https://shop.test/p/1']
        self.assertEqual(entry['store'], 'shop')
        self.assertFalse(monitor.listing_is_stale(entry, state))
        state['last_pass'] = '2999-01-01 00:00:00'  # a later pass that skipped this store
        self.assertFalse(monitor.listing_is_stale(entry, state))
        state['health']['shop / GPU']['last_ok'] = '2999-01-01 00:00:00'  # searched, not found
        self.assertTrue(monitor.listing_is_stale(entry, state))

    def test_new_only_drops_store_flagged_refurbished(self):
        refurb = Listing('GPU', 'shop.test', 'Some GPU', 'https://shop.test/p/9', 1249.99, '$1249.99', True,
                         not_new=True)
        _, state = self.run_pass({'shop': [refurb, gpu(1299, True)]})
        self.assertEqual(len(state['listings']), 2)              # option off: both tracked
        self.assertTrue(state['listings']['GPU|https://shop.test/p/9']['not_new'])
        _, state = self.run_pass({'shop': [refurb, gpu(1299, True)]}, items=({**ITEM, 'new_only': True},))
        self.assertEqual(list(state['listings']), ['GPU|https://shop.test/p/1'])

    def test_saved_copy_dropped_when_scraper_skips_it(self):
        # Saved before "New only" existed (no flag); now the scraper skips it as not new.
        storage.save_state({'listings': {'GPU|https://shop.test/p/9': {
            'item': 'GPU', 'store': 'shop', 'name': 'Some GPU', 'url': 'https://shop.test/p/9',
            'price': 1249.99, 'in_stock': True, 'last_seen': storage.now_str()}}})
        FakeScraper.skip_not_new = {'https://shop.test/p/9'}
        try:
            _, state = self.run_pass({'shop': [gpu(1299, True)]}, items=({**ITEM, 'new_only': True},))
        finally:
            FakeScraper.skip_not_new = set()
        self.assertEqual(list(state['listings']), ['GPU|https://shop.test/p/1'])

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


class CommandLineStop(unittest.TestCase):
    """python monitor.py as a service: SIGTERM (what `systemctl stop` sends) and
    Ctrl+C end the check in progress instead of killing the process."""

    def run_main(self, interval, signal_arrives, during_check=True):
        """signal_arrives(handlers) plays the signal with the handlers main() registered.
        during_check: it arrives while a store is being read, else during the wait
        between checks. Returns (handlers, should_stop() before and after per
        check, signals a repeated stop request re-raised)."""
        handlers, stops, kills = {}, [], []
        config = {'settings': {'check_interval_minutes': interval}, 'watchlist': []}

        def fake_run_once(*args, should_stop=lambda: False, **kwargs):
            stops.append(should_stop())
            if during_check:
                signal_arrives(handlers)
                stops.append(should_stop())
            return {'listings': [], 'alerts': [], 'stopped': True}

        def wait_between_checks(seconds, should_stop):
            assert len(stops) == 1, 'a second check ran after the signal'
            signal_arrives(handlers)

        with (mock.patch('signal.signal', lambda signum, fn: handlers.__setitem__(signum, fn)),
              mock.patch('monitor.os.kill', lambda pid, sig: kills.append(sig)),
              mock.patch('sys.argv', ['monitor.py']),
              mock.patch.object(storage, 'load_config', lambda: config),
              mock.patch.object(storage, 'load_state', lambda: {}),
              mock.patch.object(monitor, 'run_once', fake_run_once),
              mock.patch.object(monitor, '_pause', wait_between_checks),
              mock.patch.object(monitor.time, 'sleep',  # a plain sleep would ignore the signal
                                side_effect=AssertionError('the wait between checks must be _pause()')),
              mock.patch.object(monitor, 'log')):
            monitor.main()
        return handlers, stops, kills

    def test_sigterm_during_a_check_ends_it(self):
        handlers, stops, _ = self.run_main(0, lambda h: h[signal.SIGTERM](signal.SIGTERM, None))
        self.assertEqual(stops, [False, True])
        self.assertEqual(set(handlers), {signal.SIGTERM, signal.SIGINT})

    def test_sigterm_during_the_wait_exits_without_another_check(self):
        _, stops, _ = self.run_main(30, lambda h: h[signal.SIGTERM](signal.SIGTERM, None), during_check=False)
        self.assertEqual(stops, [False])

    def test_ctrl_c_is_the_same_orderly_stop(self):
        _, stops, _ = self.run_main(0, lambda h: h[signal.SIGINT](signal.SIGINT, None))
        self.assertEqual(stops, [False, True])

    def test_second_signal_ends_it_at_once(self):
        _, _, kills = self.run_main(0, lambda h: h[signal.SIGTERM](signal.SIGTERM, None)
                                    or h[signal.SIGTERM](signal.SIGTERM, None))
        self.assertEqual(kills, [signal.SIGTERM])


if __name__ == '__main__':
    unittest.main()
