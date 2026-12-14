"""
Tests for double-faced card back-face search, back-face image indexing, and back-face picture-check guards:
- database.py: back_image_uri import, printing_back_images, search_card / search_card_exact / find_printings on front & back faces
- image_index.py: building, loading, validating, preserving, and searching back-face hashes (and v2 embeddings)
- printing_check.py / server/card_data.py: missing_printings and index_status accounting for back faces, live_read & check on back faces
- identification.py: skipping front-face-only picture contradiction when a read matches an unindexed back face (OCR and AI)
"""
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))

from card_scanner.core import image_index, printing_check
from card_scanner.core.database import CardDatabase
from card_scanner.core.identification import Identification
from card_scanner.core.printing_check import PrintingCheck, is_back_face_read


def _synthetic_card(seed):
    """Distinct synthetic RGB card picture (260 x 360) whose phash is far from other seeds."""
    rng = np.random.default_rng(seed)
    small = rng.integers(0, 256, size=(16, 12, 3), dtype=np.uint8)
    return cv2.resize(small, (260, 360), interpolation=cv2.INTER_LINEAR)


def _write_jpg(path, rgb):
    ok, buf = cv2.imencode('.jpg', cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, 95])
    assert ok
    Path(path).write_bytes(buf.tobytes())


def _scryfall_dfc(card_id, name, set_code, number, front_url, back_url, layout='transform', oracle_id='oid-hulk'):
    front_name, back_name = name.split(' // ')
    return {
        'id': card_id,
        'oracle_id': oracle_id,
        'name': name,
        'set': set_code,
        'set_name': set_code.upper(),
        'collector_number': number,
        'rarity': 'mythic',
        'layout': layout,
        'frame': '2015',
        'finishes': ['foil'],
        'released_at': '2026-06-26',
        'legalities': {'commander': 'legal'},
        'card_faces': [
            {'name': front_name, 'image_uris': {'normal': front_url}, 'oracle_text': 'Transform', 'colors': ['G']},
            {'name': back_name, 'image_uris': {'normal': back_url}, 'oracle_text': 'Trample', 'colors': ['G']},
        ],
    }


def _scryfall_single(card_id, name, set_code, number, image_url, oracle_id=None):
    return {
        'id': card_id,
        'oracle_id': oracle_id or f'oid-{card_id}',
        'name': name,
        'set': set_code,
        'set_name': set_code.upper(),
        'collector_number': number,
        'rarity': 'rare',
        'layout': 'normal',
        'frame': '2015',
        'finishes': ['nonfoil', 'foil'],
        'released_at': '2026-06-26',
        'legalities': {'commander': 'legal'},
        'image_uris': {'normal': image_url},
        'oracle_text': 'Text',
        'colors': ['U'],
    }


class DatabaseBackFaceAndSearch(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = CardDatabase(Path(self.tmp.name) / 'cards.db')
        cards = [
            _scryfall_dfc(
                '481166c5-6a16-469c-91bd-abf291b5db49',
                'Bruce Banner // The Incredible Hulk',
                'msh', '390',
                'https://example.test/hulk-front.jpg',
                'https://example.test/hulk-back.jpg',
            ),
            _scryfall_dfc(
                'e0dbbdcf-84e1-494f-8b8c-0a094f603fa9',
                'Bruce Banner // The Incredible Hulk',
                'msh', '49',
                'https://example.test/hulk49-front.jpg',
                'https://example.test/hulk49-back.jpg',
            ),
            _scryfall_single(
                '11111111-1111-1111-1111-111111111111',
                'The Indomitable',
                'lcc', '43',
                'https://example.test/indomitable.jpg',
            ),
            _scryfall_single(
                '22222222-2222-2222-2222-222222222222',
                'Brave Brawler',
                'm20', '1',
                'https://example.test/brawler.jpg',
            ),
            {
                # Split card: both faces on one physical side (top-level image_uris) -> no back_image_uri
                'id': '33333333-3333-3333-3333-333333333333',
                'oracle_id': 'oid-fire-ice',
                'name': 'Fire // Ice',
                'set': 'mh2',
                'set_name': 'MH2',
                'collector_number': '290',
                'rarity': 'uncommon',
                'layout': 'split',
                'frame': '2015',
                'finishes': ['nonfoil'],
                'released_at': '2021-06-18',
                'legalities': {'commander': 'legal'},
                'image_uris': {'normal': 'https://example.test/fire-ice.jpg'},
                'card_faces': [{'name': 'Fire'}, {'name': 'Ice'}],
            },
        ]
        self.db.populate_database(cards)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_import_stores_back_image_uri_only_for_two_sided_cards(self):
        hulk = self.db.get_card_by_id('481166c5-6a16-469c-91bd-abf291b5db49')
        self.assertEqual(hulk['image_uri'], 'https://example.test/hulk-front.jpg')
        self.assertEqual(hulk['back_image_uri'], 'https://example.test/hulk-back.jpg')

        split = self.db.get_card_by_id('33333333-3333-3333-3333-333333333333')
        self.assertIsNone(split['back_image_uri'])

        single = self.db.get_card_by_id('11111111-1111-1111-1111-111111111111')
        self.assertIsNone(single['back_image_uri'])

        backs = dict(self.db.printing_back_images())
        self.assertEqual(backs, {
            '481166c5-6a16-469c-91bd-abf291b5db49': 'https://example.test/hulk-back.jpg',
            'e0dbbdcf-84e1-494f-8b8c-0a094f603fa9': 'https://example.test/hulk49-back.jpg',
        })

    def test_search_card_finds_dfc_by_front_back_and_partial_back_face(self):
        front = self.db.search_card('Bruce Banner', fuzzy=True)
        self.assertEqual(front['name'], 'Bruce Banner // The Incredible Hulk')
        self.assertEqual(front['match'], 'name')

        back = self.db.search_card('The Incredible Hulk', fuzzy=True)
        self.assertEqual(back['name'], 'Bruce Banner // The Incredible Hulk')
        self.assertEqual(back['match'], 'name')

        partial_back = self.db.search_card('THE INCREDIBLE', fuzzy=True)
        self.assertEqual(partial_back['name'], 'Bruce Banner // The Incredible Hulk')

    def test_search_card_exact_and_find_printings_match_back_face(self):
        exact = self.db.search_card_exact('The Incredible Hulk', '0390')
        self.assertIsNotNone(exact)
        self.assertEqual(exact['id'], '481166c5-6a16-469c-91bd-abf291b5db49')
        self.assertEqual(exact['match'], 'name_number')

        resolved, printings = self.db.find_printings('The Incredible Hulk')
        self.assertEqual(resolved, 'Bruce Banner // The Incredible Hulk')
        self.assertEqual({p['number'] for p in printings}, {'49', '390'})

    def test_game_payloads_and_details_expose_back_image_uri(self):
        from card_scanner.games.mtg import Magic
        from card_scanner.server.captures import added_card_event

        game = Magic(self.db)
        hulk = self.db.get_card_by_id('481166c5-6a16-469c-91bd-abf291b5db49')
        single = self.db.get_card_by_id('11111111-1111-1111-1111-111111111111')

        self.assertEqual(game.card_payload(hulk)['back_image_uri'], 'https://example.test/hulk-back.jpg')
        self.assertEqual(game.card_payload(single)['back_image_uri'], '')

        details = game.card_details([hulk['id'], single['id']])
        self.assertEqual(details[hulk['id']]['back_image_uri'], 'https://example.test/hulk-back.jpg')
        self.assertEqual(details[single['id']]['back_image_uri'], '')

        printings = {p['id']: p for p in game.printings('Bruce Banner // The Incredible Hulk')}
        self.assertEqual(printings[hulk['id']]['back_image_uri'], 'https://example.test/hulk-back.jpg')

        ev = added_card_event(game, hulk, 'foil', 1, row_id=7)
        self.assertEqual(ev['back_image_uri'], 'https://example.test/hulk-back.jpg')


class BackFaceImageIndex(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.images = self.root / 'images'
        self.images.mkdir()
        self.index_dir = self.root / 'index'
        self.db = CardDatabase(self.root / 'cards.db')

        self.hulk_id = '481166c5-6a16-469c-91bd-abf291b5db49'
        self.hulk49_id = 'e0dbbdcf-84e1-494f-8b8c-0a094f603fa9'
        self.other_id = '11111111-1111-1111-1111-111111111111'

        self.hulk_front = _synthetic_card(101)
        self.hulk_back = _synthetic_card(102)
        self.hulk49_front = _synthetic_card(103)
        self.hulk49_back = _synthetic_card(104)
        self.other_img = _synthetic_card(105)

        _write_jpg(self.images / f'{self.hulk_id}.jpg', self.hulk_front)
        _write_jpg(self.images / f'{self.hulk_id}_back.jpg', self.hulk_back)
        _write_jpg(self.images / f'{self.hulk49_id}.jpg', self.hulk49_front)
        _write_jpg(self.images / f'{self.hulk49_id}_back.jpg', self.hulk49_back)
        _write_jpg(self.images / f'{self.other_id}.jpg', self.other_img)

        self.db.populate_database([
            _scryfall_dfc(self.hulk_id, 'Bruce Banner // The Incredible Hulk', 'msh', '390',
                          'https://example.test/390f.jpg', 'https://example.test/390b.jpg'),
            _scryfall_dfc(self.hulk49_id, 'Bruce Banner // The Incredible Hulk', 'msh', '49',
                          'https://example.test/49f.jpg', 'https://example.test/49b.jpg'),
            _scryfall_single(self.other_id, 'The Indomitable', 'lcc', '43', 'https://example.test/o.jpg'),
        ])

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_build_indexes_back_faces_and_distances_match_either_side(self):
        res = image_index.build(
            self.db.printing_images(), self.index_dir, image_dir=self.images, fetch=False, log=lambda *_: None,
            back_printings=self.db.printing_back_images(),
        )
        self.assertEqual(res.reason, 'done')
        self.assertEqual(res[0], 3)       # 3 front printings
        self.assertEqual(res[1], 5)       # 3 fronts + 2 backs newly added
        self.assertEqual(res[2], 0)

        idx = image_index.ImageIndex.load(self.index_dir)
        self.assertIsNotNone(idx)
        self.assertEqual(len(idx), 3)
        self.assertTrue(idx.has_back(self.hulk_id))
        self.assertTrue(idx.has_back(self.hulk49_id))
        self.assertFalse(idx.has_back(self.other_id))

        # Back face picture matches printing 390 directly at distance ~0 without competing with front face
        d_back = idx.distances(image_index.hash_card(self.hulk_back))
        self.assertEqual(idx.ids[int(np.argmin(d_back))], self.hulk_id)
        self.assertLess(int(d_back[idx.row(self.hulk_id)]), 20)

        # Front face picture also matches printing 390
        d_front = idx.distances(image_index.hash_card(self.hulk_front))
        self.assertEqual(idx.ids[int(np.argmin(d_front))], self.hulk_id)
        self.assertLess(int(d_front[idx.row(self.hulk_id)]), 20)

        # PrintingCheck.check and live_read recognize the back face as MSH #390
        pc = PrintingCheck(self.db, self.index_dir, self.root / 'check.jsonl', mode='off')
        self.assertEqual(pc.missing_printings(), 0)
        self.assertTrue(pc.has_back(self.hulk_id))
        verdict = pc.check(self.hulk_back, self.hulk_id)
        self.assertEqual(verdict['verdict'], 'agree')
        self.assertEqual(verdict['best']['id'], self.hulk_id)

        reading = pc.live_read(self.hulk_back, self.hulk_back, ocr=None, accept_image_alone=True)
        self.assertIsNotNone(reading)
        self.assertEqual(reading['card']['id'], self.hulk_id)
        self.assertEqual(reading['path'], 'image')

    def test_missing_printings_counts_missing_back_faces_until_built(self):
        # Build front faces only first
        image_index.build(
            self.db.printing_images(), self.index_dir, image_dir=self.images, fetch=False, log=lambda *_: None,
        )
        pc = PrintingCheck(self.db, self.index_dir, self.root / 'check.jsonl', mode='off')
        self.assertEqual(pc.missing_printings(), 2)
        self.assertFalse(pc.has_back(self.hulk_id))

        # Now extend with back faces
        res = image_index.build(
            self.db.printing_images(), self.index_dir, image_dir=self.images, fetch=False, log=lambda *_: None,
            back_printings=self.db.printing_back_images(),
        )
        self.assertEqual(res[1], 2)       # only the 2 missing back faces fetched
        self.assertEqual(pc.missing_printings(), 0)

        # A front-only rebuild preserves already-indexed back faces
        image_index.build(
            self.db.printing_images(), self.index_dir, image_dir=self.images, fetch=False, log=lambda *_: None,
        )
        idx = image_index.ImageIndex.load(self.index_dir)
        self.assertTrue(idx.has_back(self.hulk_id))
        self.assertTrue(idx.has_back(self.hulk49_id))

    def test_export_archive_stays_three_file_v1_compatible(self):
        image_index.build(
            self.db.printing_images(), self.index_dir, image_dir=self.images, fetch=False, log=lambda *_: None,
            back_printings=self.db.printing_back_images(),
        )
        buf = io.BytesIO()
        manifest = image_index.export_archive(self.index_dir, buf)
        self.assertNotIn('backs', manifest)
        with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
            self.assertEqual(len(zf.namelist()), 3)

    def test_corrupt_back_face_file_falls_back_cleanly_to_front_faces(self):
        image_index.build(
            self.db.printing_images(), self.index_dir, image_dir=self.images, fetch=False, log=lambda *_: None,
            back_printings=self.db.printing_back_images(),
        )
        manifest = json.loads((self.index_dir / image_index.MANIFEST).read_text())
        (self.index_dir / manifest['backs']['hashes']).write_bytes(b'corrupt')
        idx = image_index.ImageIndex.load(self.index_dir)
        self.assertIsNotNone(idx)
        self.assertEqual(len(idx), 3)
        self.assertEqual(idx.back_ids, [])

    def test_v2_embeddings_also_cover_back_faces(self):
        class FakeEmbedder:
            def embed_int8(self, rgb):
                h = image_index.hash_card(rgb)
                vec = np.frombuffer(h + h[:32], dtype=np.uint8).astype(np.float32) - 127.5
                vec /= np.linalg.norm(vec) + 1e-6
                return np.clip(np.round(vec * 127.0), -127, 127).astype(np.int8)

            def embed(self, rgb):
                return self.embed_int8(rgb).astype(np.float32)

        emb = FakeEmbedder()
        image_index.build(
            self.db.printing_images(), self.index_dir, image_dir=self.images, fetch=False, log=lambda *_: None,
            embedder=emb, back_printings=self.db.printing_back_images(),
        )
        idx = image_index.ImageIndex.load(self.index_dir)
        self.assertTrue(idx.has_embeddings)
        self.assertIsNotNone(idx.back_embeds)
        sims = idx.embed_similarities(emb.embed(self.hulk_back))
        self.assertEqual(idx.ids[int(np.argmax(sims))], self.hulk_id)
        self.assertGreater(float(sims[idx.row(self.hulk_id)]), 0.99)


class BackFaceContradictionGuard(unittest.TestCase):

    def test_is_back_face_read(self):
        hulk = {'name': 'Bruce Banner // The Incredible Hulk', 'flavor_name': None}
        self.assertTrue(is_back_face_read('THE INCREDIBLE', hulk))
        self.assertTrue(is_back_face_read('The Incredible Hulk', hulk))
        self.assertFalse(is_back_face_read('Bruce Banner', hulk))
        self.assertFalse(is_back_face_read('Bruce Banner // The Incredible Hulk', hulk))

        # Single-faced cards (including Deadpool Lightning Bolt -> Lightning Strike) are never back-face reads
        self.assertFalse(is_back_face_read('Lightning', {'name': 'Lightning Strike', 'flavor_name': None}))
        # Card name containing '//' without spaces is not a double-faced separator
        self.assertFalse(is_back_face_read('SP//dr, Piloted by Peni', {'name': 'SP//dr, Piloted by Peni', 'flavor_name': None}))

    def _make_ident(self, has_back=False, disagrees=True, contradicts=False, verdict='disagree'):
        ident = Identification.__new__(Identification)
        ident.settings = {'reading_mode': 'evidence', 'reading_accept_image_alone': True}
        ident.log_callback = None
        ident.ocr_enabled = True
        ident.ai_enabled = False
        ident.card_identifier = None
        ident.foil_marker = None
        ident.reading_log = None

        evidence = mock.Mock()
        evidence.has_back.return_value = has_back
        evidence.disagrees.return_value = disagrees
        evidence.contradicts.return_value = contradicts
        evidence.verdict_of.return_value = verdict
        ident.evidence = evidence
        return ident

    def test_ocr_back_face_read_is_not_stripped_when_back_face_unindexed(self):
        ident = self._make_ident(has_back=False, disagrees=True, contradicts=False)
        img = np.zeros((40, 30, 3), np.uint8)
        ocr_info = {'name': 'THE INCREDIBLE', 'collector_number': '0390', 'set_code': 'MSH', 'foil': 'foil'}
        ocr_card = {'id': 'hulk-390', 'name': 'Bruce Banner // The Incredible Hulk', 'flavor_name': None}

        self.assertFalse(ident._contradicted_by_picture(img, img, ocr_info, ocr_card))
        ident.evidence.disagrees.assert_not_called()
        ident.evidence.contradicts.assert_not_called()

    def test_ocr_back_face_read_is_checked_once_back_face_is_indexed(self):
        ident = self._make_ident(has_back=True, disagrees=True, contradicts=False)
        img = np.zeros((40, 30, 3), np.uint8)
        ocr_info = {'name': 'THE INCREDIBLE', 'collector_number': '0390', 'set_code': 'MSH', 'foil': 'foil'}
        ocr_card = {'id': 'hulk-390', 'name': 'Bruce Banner // The Incredible Hulk', 'flavor_name': None}

        self.assertTrue(ident._contradicted_by_picture(img, img, ocr_info, ocr_card))
        ident.evidence.disagrees.assert_called_once()

    def test_single_faced_partial_name_is_still_contradicted(self):
        ident = self._make_ident(has_back=False, disagrees=True, contradicts=False)
        img = np.zeros((40, 30, 3), np.uint8)
        ocr_info = {'name': 'Lightning', 'collector_number': '042', 'set_code': 'GN2', 'foil': 'foil'}
        ocr_card = {'id': 'gn2-42', 'name': 'Lightning Strike', 'flavor_name': None}

        self.assertTrue(ident._contradicted_by_picture(img, img, ocr_info, ocr_card))

    def test_ai_back_face_answer_is_not_stripped_when_back_face_unindexed(self):
        ident = self._make_ident(has_back=False, verdict='disagree')
        img = np.zeros((40, 30, 3), np.uint8)
        card_info = {'name': 'The Incredible Hulk', 'collector_number': '0390', 'set_code': 'MSH'}
        found = {'id': 'hulk-390', 'name': 'Bruce Banner // The Incredible Hulk', 'flavor_name': None}

        fake_game = mock.Mock()
        fake_game.identify.return_value = found
        with mock.patch('card_scanner.core.identification.games.active', return_value=fake_game):
            got = ident._checked_against_picture(img, card_info)
        self.assertEqual(got, card_info)
        ident.evidence.verdict_of.assert_not_called()

        # Once the back face IS indexed, a disagreeing picture still sends it to review
        ident.evidence.has_back.return_value = True
        with mock.patch('card_scanner.core.identification.games.active', return_value=fake_game):
            got2 = ident._checked_against_picture(img, card_info)
        self.assertEqual((got2['collector_number'], got2['set_code']), ('', ''))

    def test_index_status_and_start_index_update_include_back_faces(self):
        from card_scanner.server import card_data, state

        class FakeDb:
            def printing_images(self):
                return [('p1', 'https://example.test/p1.jpg'), ('p2', 'https://example.test/p2.jpg')]

            def printing_back_images(self):
                return [('p1', 'https://example.test/p1b.jpg')]

            def printing_frames(self):
                return {}

        class FakeIdx:
            built = '2026-12-14 00:00:00'
            embeds = None

            def __init__(self, backs):
                self._backs = set(backs)

            def row(self, pid):
                return 0 if pid in ('p1', 'p2') else None

            def has_back(self, pid):
                return pid in self._backs

        class FakeCheck:
            def __init__(self, idx, folder):
                self._idx = idx
                self.index_folder = folder

            def index(self):
                return self._idx

        with tempfile.TemporaryDirectory() as tmp:
            old_db, old_pc = state.services.database, state.services.printing_check
            try:
                state.services.database = FakeDb()
                state.services.printing_check = FakeCheck(FakeIdx(backs=[]), Path(tmp))
                status = card_data.index_status()
                self.assertEqual((status['printings'], status['indexed'], status['missing']), (2, 1, 1))

                state.services.printing_check = FakeCheck(FakeIdx(backs=['p1']), Path(tmp))
                status2 = card_data.index_status()
                self.assertEqual((status2['printings'], status2['indexed'], status2['missing']), (2, 2, 0))
            finally:
                state.services.database = old_db
                state.services.printing_check = old_pc


if __name__ == '__main__':
    unittest.main()
