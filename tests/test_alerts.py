import io
import json
import unittest
import urllib.error
from unittest import mock

import alerts
from alerts import Notifier, evaluate
from common import Listing

SETTINGS = {'alert_drop_percent': 5}


def listing(price=1000.0, in_stock=True):
    return Listing('GPU', 'example.com', 'Some GPU', 'https://example.com/p', price, f'${price}', in_stock)


def prev(price=1000.0, in_stock=True):
    return {'price': price, 'in_stock': in_stock}


class Evaluate(unittest.TestCase):
    def test_first_sight_without_target_is_quiet(self):
        self.assertIsNone(evaluate(listing(), None, {}, SETTINGS))

    def test_first_sight_under_target(self):
        self.assertEqual(evaluate(listing(900), None, {'max_price': 950}, SETTINGS)[0], 'under_max')

    def test_first_sight_over_target(self):
        self.assertIsNone(evaluate(listing(1000), None, {'max_price': 950}, SETTINGS))

    def test_restock(self):
        self.assertEqual(evaluate(listing(), prev(in_stock=False), {}, SETTINGS)[0], 'restock')

    def test_still_in_stock_is_quiet(self):
        self.assertIsNone(evaluate(listing(), prev(), {}, SETTINGS))

    def test_out_of_stock_never_alerts(self):
        self.assertIsNone(evaluate(listing(in_stock=False), prev(in_stock=False), {}, SETTINGS))

    def test_no_price_never_alerts(self):
        self.assertIsNone(evaluate(listing(price=None), prev(in_stock=False), {}, SETTINGS))

    def test_crossed_under_target(self):
        self.assertEqual(evaluate(listing(940), prev(990), {'max_price': 950}, SETTINGS)[0], 'under_max')

    def test_already_under_target_is_quiet(self):
        self.assertIsNone(evaluate(listing(930), prev(940), {'max_price': 950}, SETTINGS))

    def test_drop_at_threshold(self):
        self.assertEqual(evaluate(listing(950), prev(1000), {}, SETTINGS)[0], 'drop')

    def test_small_drop_is_quiet(self):
        self.assertIsNone(evaluate(listing(960), prev(1000), {}, SETTINGS))

    def test_item_drop_percent_overrides_setting(self):
        self.assertEqual(evaluate(listing(980), prev(1000), {'alert_drop_percent': 2}, SETTINGS)[0], 'drop')


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Discord(unittest.TestCase):
    def test_no_webhook_sends_nothing_but_calls_back(self):
        seen = []
        n = Notifier('', on_alert=lambda l, k, r: seen.append(k))
        with mock.patch('urllib.request.urlopen') as urlopen:
            self.assertFalse(n.deals([(listing(), 'restock', 'Back')]))
        urlopen.assert_not_called()
        self.assertEqual(seen, ['restock'])

    def test_batches_of_ten_embeds(self):
        sent = []

        def fake_urlopen(req, timeout):
            sent.append(json.loads(req.data))
            self.assertNotIn('Python-urllib', req.get_header('User-agent'))
            return FakeResponse(b'')

        with mock.patch('urllib.request.urlopen', fake_urlopen):
            ok = Notifier('https://discord.test/hook').deals([(listing(), 'drop', 'x')] * 23)
        self.assertTrue(ok)
        self.assertEqual([len(p['embeds']) for p in sent], [10, 10, 3])
        self.assertEqual(sent[0]['embeds'][0]['fields'][0]['value'], '$1,000.00')

    def test_rate_limit_is_retried(self):
        calls = []

        def fake_urlopen(req, timeout):
            calls.append(1)
            if len(calls) == 1:
                raise urllib.error.HTTPError(req.full_url, 429, 'slow down', {},
                                             io.BytesIO(b'{"retry_after": 0}'))
            return FakeResponse(b'')

        with mock.patch('urllib.request.urlopen', fake_urlopen), mock.patch.object(alerts.time, 'sleep'):
            self.assertTrue(Notifier('https://discord.test/hook').deals([(listing(), 'drop', 'x')]))
        self.assertEqual(len(calls), 2)

    def test_bad_webhook_reports_failure(self):
        def fake_urlopen(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 404, 'nope', {}, io.BytesIO(b'Unknown Webhook'))

        n = Notifier('https://discord.test/hook')
        with mock.patch('urllib.request.urlopen', fake_urlopen), mock.patch.object(alerts, 'log') as logged:
            self.assertFalse(n.deals([(listing(), 'drop', 'x')]))
        self.assertIn('HTTP 404', logged.call_args[0][0])
        self.assertEqual(n.unsent, [])  # a dead webhook isn't worth retrying

    def capture(self):
        sent = []

        def fake_urlopen(req, timeout):
            sent.append(json.loads(req.data))
            return FakeResponse(b'')
        return sent, mock.patch('urllib.request.urlopen', fake_urlopen)

    def test_mentions_ping_in_their_own_message(self):
        sent, patch = self.capture()
        urgent, normal = listing(900), listing(1200)
        with patch:
            Notifier('https://discord.test/hook').deals(
                [(urgent, 'under_max', 'x'), (normal, 'drop', 'y')],
                mentions=lambda l: ['123456789012345678', 'role:876543210987654321', 'here']
                if l is urgent else [])
        pinged = next(p for p in sent if 'content' in p)
        self.assertEqual(pinged['content'], '<@123456789012345678> <@&876543210987654321> @here')
        self.assertEqual(pinged['allowed_mentions'], {'parse': ['everyone'], 'users': ['123456789012345678'],
                                                      'roles': ['876543210987654321']})
        self.assertEqual(len(pinged['embeds']), 1)
        self.assertEqual(len(sent), 2)

    def test_plain_names_shown_but_cannot_ping(self):
        tokens, allowed = alerts.parse_mentions(['wade', '@Bob'])
        self.assertEqual(tokens, ['@wade', '@Bob'])
        self.assertEqual(allowed, {'parse': [], 'users': [], 'roles': []})

    def test_quiet_hours_send_only_urgent(self):
        sent, patch = self.capture()
        urgent, normal = listing(900), listing(1200)
        n = Notifier('https://discord.test/hook', quiet=True)
        with patch, mock.patch.object(alerts, 'log'):
            n.deals([(urgent, 'under_max', 'x'), (normal, 'drop', 'y')], urgent=lambda l: l is urgent)
            n.text('store broken')
        self.assertEqual([len(p['embeds']) for p in sent], [1])

    def test_unreachable_discord_queues_for_retry(self):
        def fake_urlopen(req, timeout):
            raise urllib.error.URLError('no internet')

        n = Notifier('https://discord.test/hook')
        with mock.patch('urllib.request.urlopen', fake_urlopen), mock.patch.object(alerts, 'log'):
            self.assertFalse(n.deals([(listing(), 'drop', 'x')]))
        self.assertEqual(len(n.unsent), 1)


if __name__ == '__main__':
    unittest.main()
