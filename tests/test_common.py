import unittest

from common import (canonical_url, in_quiet_hours, name_matches, parse_hhmm, parse_price,
                    price_ok, retailer_of)


class ParsePrice(unittest.TestCase):
    CASES = [
        ('$549.00', 549.0),
        ('$1,099.99', 1099.99),
        ('Now $1,299.99', 1299.99),
        ('$ 1,499 .99', 1499.99),               # Newegg: dollars and cents in separate elements
        ('$1,599 00', 1599.0),                  # B&H: superscript cents with no dot
        ('$1,599 00 12 Mos. Promo', 1599.0),
        ('$1,649.99\nWas $1,799.99', 1649.99),  # first price wins
        ('$12', 12.0),
        ('Sold out', None),
        ('', None),
        (None, None),
    ]

    def test_cases(self):
        for text, expected in self.CASES:
            with self.subTest(text=text):
                self.assertEqual(parse_price(text), expected)

    def test_cents_not_glued_to_following_number(self):
        # "1,599 00 12" must not read as 1599.0012 or 159900.
        self.assertEqual(parse_price('$1,599 0012'), 1599.0)


class CanonicalUrl(unittest.TestCase):
    def test_amazon_reduced_to_asin(self):
        url = 'https://www.amazon.com/Gigabyte-GeForce/dp/B0DT7GHQMD/ref=sr_1_3?crid=X&qid=1&sr=8-3'
        self.assertEqual(canonical_url(url), 'https://www.amazon.com/dp/B0DT7GHQMD')

    def test_tracking_params_dropped_meaningful_kept(self):
        url = 'https://www.newegg.com/p/N82E1?Item=N82E1&utm_source=x&ref=abc#reviews'
        self.assertEqual(canonical_url(url), 'https://www.newegg.com/p/N82E1?Item=N82E1')

    def test_newegg_sponsored_tag_dropped(self):
        # cm_sp changes with the ad slot each load; keeping it made one product
        # look like a new one every check.
        a = 'https://www.newegg.com/p/3D5-003E-00TS3?Item=9SIB11NKGF3235&cm_sp=SP-_-4033837-_--_-2-_-9'
        b = 'https://www.newegg.com/p/3D5-003E-00TS3?Item=9SIB11NKGF3235&cm_sp=SP-_-4033837-_--_-2-_-12'
        self.assertEqual(canonical_url(a), canonical_url(b))
        self.assertEqual(canonical_url(a), 'https://www.newegg.com/p/3D5-003E-00TS3?Item=9SIB11NKGF3235')

    def test_walmart_badges_dropped(self):
        a = 'https://www.walmart.com/ip/MSI-RTX-5070-Ti/16103918198?classType=REGULAR&athbdg=L1200&from=/search'
        b = 'https://www.walmart.com/ip/MSI-RTX-5070-Ti/16103918198?classType=REGULAR&from=/search'
        self.assertEqual(canonical_url(a), 'https://www.walmart.com/ip/MSI-RTX-5070-Ti/16103918198')
        self.assertEqual(canonical_url(a), canonical_url(b))

    def test_walmart_split_price(self):
        self.assertEqual(parse_price('$ 1,599 95'), 1599.95)
        self.assertEqual(parse_price('$ 879 99'), 879.99)

    def test_retailer_of(self):
        self.assertEqual(retailer_of('https://www.bestbuy.com/site/x'), 'bestbuy.com')
        self.assertEqual(retailer_of('https://us-store.msi.com/x'), 'us-store.msi.com')


class NameMatches(unittest.TestCase):
    ITEM = {'include': ['5070 ti'], 'exclude': ['laptop', 'water block']}

    def test_spacing_variants_match(self):
        for name in ('RTX 5070 Ti OC', 'RTX 5070Ti', 'RTX 5070-Ti'):
            with self.subTest(name=name):
                self.assertTrue(name_matches(name, self.ITEM))

    def test_no_partial_word_match(self):
        # "ti" must not match inside another word, and 5070 alone isn't a 5070 Ti.
        self.assertFalse(name_matches('RTX 5070 Titanium Edition', self.ITEM))
        self.assertFalse(name_matches('RTX 5070 12GB', self.ITEM))

    def test_exclude(self):
        self.assertFalse(name_matches('Gaming Laptop with RTX 5070 Ti', self.ITEM))
        self.assertFalse(name_matches('EK Water Block for 5070 Ti', self.ITEM))

    def test_no_filters_matches_everything(self):
        self.assertTrue(name_matches('Anything at all', {}))
        self.assertTrue(name_matches('Anything at all', {'query': 'steam deck'}))

    def test_blank_include_falls_back_to_model_numbers_in_query(self):
        item = {'query': 'RTX 5080', 'include': []}
        self.assertTrue(name_matches('PNY GeForce RTX 5080 OC', item))
        self.assertFalse(name_matches('MSI GeForce RTX 5070 Ti Gaming Trio', item))


class NewOnly(unittest.TestCase):
    ITEM = {'include': ['5070 ti'], 'new_only': True}

    def test_not_new_listings_skipped(self):
        for name in ('ASUS RTX 5070 Ti (Renewed)', 'Refurbished MSI RTX 5070 Ti', 'RTX 5070 Ti - Used',
                     'Open-Box RTX 5070 Ti', 'RTX 5070 Ti Pre-Owned', 'Restored RTX 5070 Ti',
                     'RTX 5070 Ti Refreshed', 'Manufacturer Recertified RTX 5070 Ti'):
            with self.subTest(name=name):
                self.assertFalse(name_matches(name, self.ITEM))

    def test_new_listings_kept(self):
        for name in ('MSI GeForce RTX 5070 Ti 16G VENTUS 3X OC', 'RTX 5070 Ti Focused Cooling Edition',
                     'RTX 5070 Ti, Used by pros'.replace('Used', 'Loved')):
            with self.subTest(name=name):
                self.assertTrue(name_matches(name, self.ITEM))

    def test_off_by_default(self):
        self.assertTrue(name_matches('ASUS RTX 5070 Ti (Renewed)', {'include': ['5070 ti']}))


class QuietHours(unittest.TestCase):
    def at(self, hhmm):
        import datetime
        h, m = map(int, hhmm.split(':'))
        return datetime.datetime(2026, 1, 1, h, m)

    def test_window_across_midnight(self):
        s = {'quiet_start': '23:00', 'quiet_end': '7:00'}
        self.assertTrue(in_quiet_hours(s, self.at('23:30')))
        self.assertTrue(in_quiet_hours(s, self.at('06:59')))
        self.assertFalse(in_quiet_hours(s, self.at('07:00')))
        self.assertFalse(in_quiet_hours(s, self.at('12:00')))

    def test_daytime_window_and_off(self):
        self.assertTrue(in_quiet_hours({'quiet_start': '09:00', 'quiet_end': '17:00'}, self.at('12:00')))
        self.assertFalse(in_quiet_hours({}, self.at('03:00')))
        self.assertFalse(in_quiet_hours({'quiet_start': 'nope', 'quiet_end': '7:00'}, self.at('03:00')))

    def test_parse(self):
        self.assertEqual(parse_hhmm('7:5'), '07:05')
        self.assertEqual(parse_hhmm(''), '')
        with self.assertRaises(ValueError):
            parse_hhmm('25:00')


class PriceLimits(unittest.TestCase):
    def test_min_price(self):
        self.assertFalse(price_ok(29.99, {'min_price': 300}))
        self.assertTrue(price_ok(None, {'min_price': 300}))  # unknown price isn't judged
        self.assertTrue(price_ok(29.99, {}))


if __name__ == '__main__':
    unittest.main()
