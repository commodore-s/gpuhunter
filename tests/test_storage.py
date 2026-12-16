"""Built-in store definitions reaching existing installs (storage.sync_store_defaults)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import storage

OLD = {'name': 'shop', 'search_url': 'https://shop/?q={query}', 'item_selector': '.old', 'price_selector': '.p'}
NEW = {**OLD, 'item_selector': '.new'}


class SyncStoreDefaults(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        self.bundled, self.user = d / 'bundled.json', d / 'user.json'
        for name, value in (('DEFAULT_CONFIG', self.bundled), ('CONFIG_FILE', self.user)):
            p = mock.patch.object(storage, name, value)
            p.start()
            self.addCleanup(p.stop)
        mock.patch.object(storage, 'log').start()
        self.addCleanup(mock.patch.stopall)

    def write(self, path, retailers, **extra):
        path.write_text(json.dumps({'settings': {}, 'watchlist': [], 'retailers': retailers, **extra}))

    def stores(self):
        return {s['name']: s for s in json.loads(self.user.read_text())['retailers']}

    def test_legacy_store_updated_keeping_on_off(self):
        self.write(self.bundled, [NEW])
        self.write(self.user, [{**OLD, 'enabled': False}], settings={'discord_webhook_url': 'keep'})
        self.assertEqual(storage.sync_store_defaults(), ['shop'])
        s = self.stores()['shop']
        self.assertEqual((s['item_selector'], s['enabled']), ('.new', False))
        self.assertEqual(json.loads(self.user.read_text())['settings']['discord_webhook_url'], 'keep')

    def test_later_fix_applies_to_untouched_store(self):
        self.write(self.bundled, [OLD])
        self.write(self.user, [OLD])
        storage.sync_store_defaults()                       # records the version
        self.write(self.bundled, [NEW])
        self.assertEqual(storage.sync_store_defaults(), ['shop'])
        self.assertEqual(self.stores()['shop']['item_selector'], '.new')

    def test_check_interval_is_a_choice_not_an_edit(self):
        self.write(self.bundled, [OLD])
        self.write(self.user, [OLD])
        storage.sync_store_defaults()
        mine = {**self.stores()['shop'], 'interval_minutes': 20}  # set on the Stores tab
        self.write(self.user, [mine])
        self.write(self.bundled, [NEW])
        self.assertEqual(storage.sync_store_defaults(), ['shop'])  # still gets the fix...
        s = self.stores()['shop']
        self.assertEqual((s['item_selector'], s['interval_minutes']), ('.new', 20))  # ...and keeps the choice

    def test_user_edited_store_left_alone(self):
        self.write(self.bundled, [OLD])
        self.write(self.user, [OLD])
        storage.sync_store_defaults()
        mine = self.stores()['shop']
        mine['item_selector'] = '.my-fix'                   # edited in the app's JSON editor
        self.write(self.user, [mine])
        self.write(self.bundled, [NEW])
        self.assertEqual(storage.sync_store_defaults(), [])
        self.assertEqual(self.stores()['shop']['item_selector'], '.my-fix')

    def test_new_store_added_custom_store_kept(self):
        custom = {'name': 'mystore', 'item_selector': '.x', 'price_selector': '.y'}
        self.write(self.bundled, [OLD, {**OLD, 'name': 'brandnew'}])
        self.write(self.user, [OLD, custom])
        self.assertEqual(storage.sync_store_defaults(), ['brandnew'])
        self.assertEqual(set(self.stores()), {'shop', 'mystore', 'brandnew'})

    def test_nothing_to_do_writes_nothing(self):
        self.write(self.bundled, [OLD])
        self.write(self.user, [OLD])
        storage.sync_store_defaults()
        before = self.user.stat().st_mtime_ns
        self.assertEqual(storage.sync_store_defaults(), [])
        self.assertEqual(self.user.stat().st_mtime_ns, before)


if __name__ == '__main__':
    unittest.main()
