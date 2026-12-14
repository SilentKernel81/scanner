#!/usr/bin/env python3
"""
Decks that count only copies of their own set (decks.exact_set).

Run:  venv/bin/python tests/test_exact_set.py        (or with the others: -m unittest discover tests)

  - which copies such a deck has (core/exact_set.py): the right set or its companion, not
    from another deck's box, and no copy for two decks;
  - the decks table of a file from before gets the column without changing a deck, and the
    switch is set, kept and copied (core/decks.py: EXACT_MIGRATION).
"""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))  # the code is in src/

from card_scanner.core import storage  # noqa: E402
from card_scanner.core.decks import EXACT_MIGRATION, DeckManager  # noqa: E402
from card_scanner.core.exact_set import allot, same_release  # noqa: E402

LTR = 'The Lord of the Rings: Tales of Middle-earth'


def deck(deck_id, name, quantity=1, sets=('The Hobbit Eternal',)):
    return {'id': deck_id, 'name': name, 'cards': {'guide': {'quantity': quantity, 'sets': list(sets)}}}


def copies(set_name, quantity=1, location='BOX#1'):
    return {'key': 'guide', 'set_name': set_name, 'location': location, 'quantity': quantity}


class SameRelease(unittest.TestCase):

    def test_a_set_and_its_companion(self):
        for one, other in (('The Hobbit', 'The Hobbit Eternal'), ('Star Trek Commander', 'Star Trek'),
                           ("Marvel's Spider-Man Eternal", "Marvel's Spider-Man"), (LTR, 'Tales of Middle-earth Commander'),
                           ('Adventures in the Forgotten Realms', 'Forgotten Realms Commander'),
                           ('Streets of New Capenna', 'New Capenna Commander'),
                           ('Foundations', 'Foundations')):
            self.assertTrue(same_release(one, other), (one, other))

    def test_other_sets(self):
        for one, other in (('The Hobbit Eternal', LTR), ("Marvel's Spider-Man", 'Marvel Super Heroes'),
                           ('Star Trek Commander', 'Marvel Super Heroes Commander'), ('Commander 2013', 'Commander 2014'),
                           ('From the Vault: Legends', 'Legends'),
                           ('Duel Decks Anthology: Elves vs. Goblins', 'Duel Decks: Elves vs. Goblins'),
                           ('', '')):
            self.assertFalse(same_release(one, other), (one, other))


class Allot(unittest.TestCase):

    def test_only_the_decks_own_set_counts(self):
        decks = [deck(1, 'Green', 2)]
        self.assertEqual(allot(decks, [copies(LTR, 5)], ['Green']), {1: {'guide': 0}})
        self.assertEqual(allot(decks, [copies(LTR, 5), copies('The Hobbit')], ['Green']), {1: {'guide': 1}})

    def test_another_decks_box_is_left_alone_and_its_own_is_not(self):
        decks = [deck(1, 'Green')]
        self.assertEqual(allot(decks, [copies('The Hobbit', 1, 'Elven council ')], ['Green', 'Elven Council'])[1]['guide'], 0)
        self.assertEqual(allot(decks, [copies('The Hobbit', 1, 'green')], ['Green', 'Elven Council'])[1]['guide'], 1)

    def test_a_copy_is_for_one_deck_the_oldest_first(self):
        result = allot([deck(9, 'New', 2), deck(1, 'Old', 2)], [copies('The Hobbit', 3)], ['New', 'Old'])
        self.assertEqual((result[1]['guide'], result[9]['guide']), (3, 1))

    def test_a_deck_uses_its_own_box_before_the_pile(self):
        found = [copies('The Hobbit', 1), copies('The Hobbit', 1, 'Old')]
        result = allot([deck(1, 'Old'), deck(9, 'New')], found, ['New', 'Old'])
        self.assertEqual(result[9]['guide'], 1)

    def test_an_unknown_printing_takes_any_set(self):
        self.assertEqual(allot([deck(1, 'Green', sets=())], [copies(LTR)], ['Green'])[1]['guide'], 1)

    def test_exact_set_preference_is_case_insensitive(self):
        # Deck 1 wants 'The Hobbit Eternal' (1 copy); both 'The Hobbit' and 'the hobbit eternal' are in the pool.
        # Deck 2 wants 'The Hobbit' (1 copy). Deck 1 should take the exact-set printing regardless of casing.
        found = [copies('The Hobbit', 1), copies(' the hobbit eternal ', 1)]
        decks = [deck(1, 'First', 1, sets=('The Hobbit Eternal',)), deck(2, 'Second', 1, sets=('The Hobbit',))]
        result = allot(decks, found, ['First', 'Second'])
        self.assertEqual((result[1]['guide'], result[2]['guide']), (2, 1))


class ExactSetColumn(unittest.TestCase):

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / 'cards.db'

    def open(self):
        decks = DeckManager(self.file)
        self.addCleanup(decks.conn.close)
        return decks

    def test_a_file_from_before_keeps_its_decks(self):
        # Today's file taken back to what it was on 2026-12-13
        decks = self.open()
        decks.create('mtg', 'Elves', 'commander', 'a note')
        decks.add_card(1, 'Llanowar Elves', 'main', 3)
        decks.update(1, cover='Llanowar Elves')
        decks.create('mtg', 'Digital', 'historic', kind='arena', arena_id='a1')
        before = [{key: value for key, value in decks.get(i).items() if key != 'exact_set'} for i in (1, 2)]
        decks.conn.close()
        conn = sqlite3.connect(self.file)
        table = next(row[0] for row in conn.execute("SELECT sql FROM sqlite_master WHERE name = 'decks'"))
        old = table.replace(",\n        exact_set INTEGER NOT NULL DEFAULT 0 CHECK (exact_set IN (0, 1))", '')
        self.assertNotEqual(old, table)
        conn.execute(old.replace('decks', 'decks_old', 1))
        columns = 'id, game, name, format, notes, created_at, updated_at, cover, kind, arena_id'
        conn.execute(f'INSERT INTO decks_old SELECT {columns} FROM decks')
        conn.execute('DROP TABLE decks')
        conn.execute('ALTER TABLE decks_old RENAME TO decks')
        migrations = next(row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND sql LIKE '%applied%'"))
        conn.execute(f'DELETE FROM {migrations} WHERE name = ?', (EXACT_MIGRATION,))
        conn.commit()
        conn.close()
        decks = self.open()
        self.assertTrue(storage.applied(decks.conn, EXACT_MIGRATION))
        self.assertEqual([decks.get(i) for i in (1, 2)], [{**one, 'exact_set': 0} for one in before])

    def test_set_kept_and_copied(self):
        decks = self.open()
        deck_id = decks.create('mtg', 'Welcome', 'vintage')
        self.assertEqual(decks.get(deck_id)['exact_set'], 0)
        decks.update(deck_id, exact_set=True)
        decks.update(deck_id, name='Welcome: Green')
        self.assertEqual(decks.get(deck_id)['exact_set'], 1)
        self.assertEqual(decks.get(decks.duplicate(deck_id))['exact_set'], 1)
        self.assertEqual(decks.get(decks.duplicate(deck_id, 'arena'))['exact_set'], 0)   # paper decks only
        decks.update(deck_id, exact_set=False)
        self.assertEqual(decks.get(deck_id)['exact_set'], 0)


class ExactSetApiAndMcp(unittest.TestCase):
    """End-to-end checks for InventoryManager.copies_by_set, Magic.printing_facts, decks_api routes, and MCP tools"""

    def setUp(self):
        from unittest import mock
        from card_scanner.core.database import CardDatabase
        from card_scanner.core.inventory import InventoryManager
        from card_scanner.games.mtg import Magic
        from card_scanner.server import decks_api, state
        import card_scanner.games as games_mod

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)

        self.db = CardDatabase(db_file=root / 'cards_database.db')
        self.addCleanup(self.db.conn.close)
        self._insert_card('hob-1', 'Elvish Archdruid', 'The Hobbit Eternal', 'hoc', '204', 'Creature — Elf Druid', price=None, price_foil=None)
        self._insert_card('fdn-1', 'Elvish Archdruid', 'Foundations', 'fdn', '219', 'Creature — Elf Druid', price=0.50)
        self._insert_card('hob-2', 'Gandalf, Friend of the Shire', 'The Hobbit', 'hob', '50', 'Legendary Creature — Avatar Wizard', price=3.25)
        self._insert_card('ltr-2', 'Gandalf, Friend of the Shire', LTR, 'ltr', '50', 'Legendary Creature — Avatar Wizard', price=0.40)
        self._insert_card('hob-3', 'Forest', 'The Hobbit', 'hob', '270', 'Basic Land — Forest', price=0.10)
        self._insert_card('ltr-3', 'Forest', LTR, 'ltr', '270', 'Basic Land — Forest', price=0.15)
        self._insert_card('c21-9', 'Sol Ring', 'Commander 2021', 'c21', '263', 'Artifact', price=1.50)
        self._insert_card('hob-9', 'Sol Ring', 'The Hobbit Eternal', 'hoc', '300', 'Artifact', price=4.00)

        self.inventory = InventoryManager(db_file=root / 'collection.db')
        self.arena_inventory = InventoryManager(db_file=root / 'arena.db')
        self.decks = DeckManager(root / 'collection.db')
        for mgr in (self.inventory, self.arena_inventory, self.decks):
            self.addCleanup(mgr.conn.close)

        self.game = Magic(self.db)
        self.decks_api = decks_api
        self.client = state.app.test_client()

        for target, attr, value in (
            (decks_api, 'inventory', self.inventory),
            (decks_api, 'arena_inventory', self.arena_inventory),
            (decks_api, 'deck_store', self.decks),
            (games_mod, 'active', lambda: self.game),
            (games_mod, 'get', lambda game_id=None: self.game),
        ):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _insert_card(self, card_id, name, set_name, set_code, number, type_line, price=None, price_foil=None):
        from card_scanner.core.database import search_key
        key = search_key(name)
        self.db.conn.execute(
            '''INSERT INTO cards (id, oracle_id, name, name_search, face_name_search, set_name, set_code, collector_number,
               rarity, type_line, mana_cost, cmc, colors, color_identity, oracle_text,
               price, price_foil, price_etched, image_uri, finishes, legalities)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'rare', ?, '{1}{G}', 2, '["G"]', '["G"]', '', ?, ?, NULL,
                       'https://img.example/normal/x.jpg', '["nonfoil"]', '{"commander":"legal","vintage":"legal"}')''',
            (card_id, f'oracle-{name}', name, key, key, set_name, set_code, number, type_line, price, price_foil))
        self.db.conn.commit()

    def _add_inv(self, name, set_name, card_id, quantity=1, location='BOX#1'):
        self.inventory.add_card(
            {'name': name, 'set_name': set_name, 'set_code': '', 'number': '', 'rarity': 'rare',
             'price': 1.0, 'card_id': card_id},
            finish='regular', quantity=quantity, location=location, game='mtg')

    def test_copies_by_set_and_printing_facts(self):
        self._add_inv('Gandalf, Friend of the Shire', 'The Hobbit', 'hob-2', quantity=2, location='BOX#1')
        self._add_inv('Gandalf, Friend of the Shire', LTR, 'ltr-2', quantity=3, location='BOX#1')
        by_set = self.inventory.copies_by_set('mtg')
        self.assertEqual(len(by_set), 2)
        self.assertEqual({row['set_name']: row['quantity'] for row in by_set}, {'The Hobbit': 2, LTR: 3})

        facts = self.game.printing_facts(['hob-1', 'hob-2', None])
        self.assertEqual(facts['hob-1'], {'set': 'The Hobbit Eternal', 'set_code': 'hoc', 'number': '204', 'price': None})
        self.assertEqual(facts['hob-2'], {'set': 'The Hobbit', 'set_code': 'hob', 'number': '50', 'price': 3.25})

    def test_api_exact_set_validation_ownership_lands_sideboard_and_buylist(self):
        # Inventory: Foundations Elvish Archdruid (wrong set), Hobbit Gandalf (companion/right set),
        # LTR Forest (wrong set, but lands count in any set), Commander 2021 Sol Ring (wrong set).
        self._add_inv('Elvish Archdruid', 'Foundations', 'fdn-1', quantity=4)
        self._add_inv('Gandalf, Friend of the Shire', 'The Hobbit', 'hob-2', quantity=1)
        self._add_inv('Forest', LTR, 'ltr-3', quantity=2)
        self._add_inv('Sol Ring', 'Commander 2021', 'c21-9', quantity=1)

        deck_id = self.decks.create('mtg', 'Hobbit Welcome', 'commander')
        self.decks.add_card(deck_id, 'Gandalf, Friend of the Shire', 'commander', 1, 'hob-2')
        self.decks.add_card(deck_id, 'Elvish Archdruid', 'main', 1, 'hob-1')
        self.decks.add_card(deck_id, 'Forest', 'main', 2, 'hob-3')
        self.decks.add_card(deck_id, 'Sol Ring', 'main', 1, 'hob-9')
        # Commander "considering" (side) has Sol Ring in Commander 2021: must NOT widen main's set or hijack buylist
        self.decks.add_card(deck_id, 'Sol Ring', 'side', 1, 'c21-9')

        # Validation: non-bool rejected, Arena deck rejected
        bad = self.client.put(f'/api/decks/{deck_id}', json={'exact_set': 'yes'})
        self.assertEqual(bad.status_code, 400)
        arena_id = self.decks.create('mtg', 'Arena Deck', 'historic', kind='arena')
        bad_arena = self.client.put(f'/api/decks/{arena_id}', json={'exact_set': True})
        self.assertEqual(bad_arena.status_code, 400)

        # Turn exact_set ON
        resp = self.client.put(f'/api/decks/{deck_id}', json={'exact_set': True})
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()['deck']
        self.assertTrue(payload['exact_set'])
        by_board = {(c['name'], c['board']): c for c in payload['cards']}
        # Gandalf owned (right set), Forest owned (land in any set), Archdruid & Sol Ring NOT owned (wrong set)
        self.assertEqual(by_board[('Gandalf, Friend of the Shire', 'commander')]['owned'], 1)
        self.assertEqual(by_board[('Forest', 'main')]['owned'], 2)
        self.assertEqual(by_board[('Elvish Archdruid', 'main')]['owned'], 0)
        self.assertEqual(by_board[('Elvish Archdruid', 'main')]['owned_any'], 4)
        self.assertIsNone(by_board[('Elvish Archdruid', 'main')]['card']['price'])
        self.assertEqual(by_board[('Sol Ring', 'main')]['owned'], 0)
        self.assertEqual(by_board[('Sol Ring', 'main')]['card']['price'], 4.0)
        self.assertEqual(payload['totals']['missing'], 2)
        self.assertEqual(payload['totals']['missing_price'], 4.0)
        self.assertEqual(payload['totals']['missing_unpriced'], 1)

        # GET /api/decks reflects exact_set ownership (3 of 5 cards owned = 60%)
        listed = self.client.get('/api/decks').get_json()['decks']
        hobbit = next(d for d in listed if d['id'] == deck_id)
        self.assertEqual((hobbit['owned'], hobbit['owned_percent']), (3, 60))

        # Buylist uses played entries' printings (HOC 300 for Sol Ring, not C21 263 from side)
        buylist = self.client.get(f'/api/decks/{deck_id}/export/buylist').get_data(as_text=True).splitlines()
        self.assertEqual(buylist, ['1 Elvish Archdruid (HOC) 204', '1 Sol Ring (HOC) 300'])

        # MCP tools surface exact_set in list_decks, get_deck, check_deck, and missing_cards
        mcp_dir = str(Path(__file__).resolve().parent.parent / 'mcp_server')
        if mcp_dir not in sys.path:
            sys.path.insert(0, mcp_dir)
        import tools

        class ClientApi:
            def __init__(self, test_client):
                self._c = test_client

            def get(self, path, params=None):
                return self._c.get(path, query_string=params).get_json()

        api = ClientApi(self.client)
        mcp_list = {d['name']: d for d in tools.list_decks(api)}
        self.assertTrue(mcp_list['Hobbit Welcome'].get('exact_set'))
        self.assertNotIn('exact_set', mcp_list['Arena Deck'])
        self.assertEqual(tools.get_deck(api, 'Hobbit Welcome')['owned_means'], tools.EXACT_SET)
        self.assertEqual(tools.check_deck(api, 'Hobbit Welcome')['owned_means'], tools.EXACT_SET)
        mcp_missing = tools.missing_cards(api, 'Hobbit Welcome')
        self.assertEqual(mcp_missing['owned_means'], tools.EXACT_SET)
        self.assertEqual(mcp_missing['missing_unpriced'], 1)
        self.assertEqual(mcp_missing['missing_cards'], [
            {'name': 'Elvish Archdruid', 'missing': 1, 'price_each': None, 'printing': 'HOC #204'},
            {'name': 'Sol Ring', 'missing': 1, 'price_each': 4.0, 'printing': 'HOC #300'},
        ])


if __name__ == '__main__':
    unittest.main()
