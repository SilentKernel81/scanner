"""
Pre-modern tie-breaking (core/set_symbol.py, core/reading/decide.py:decide_premodern_tie,
and PrintingCheck.live_read / Identification._read_by_picture integration).

    venv/bin/python -m unittest discover tests -p test_premodern_tiebreak.py
"""
import copy
import sys
import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))

from card_scanner.core import image_index, printing_check, set_symbol  # noqa: E402
from card_scanner.core.reading import decide, record as reading_record  # noqa: E402
from test_printing_check import FakeReader, degraded, line, synthetic_card  # noqa: E402


def _cand(pid, sim, set_code='mrd', number='201', oracle_id='ora-1', frame='2003', border='black', released='2003-10-02'):
    return {
        'id': pid, 'similarity': sim, 'set': set_code, 'number': number,
        'oracle_id': oracle_id, 'finishes': ['nonfoil'], 'frame': frame,
        'border_color': border, 'released_at': released,
    }


def _card_with_shield(seed, frame='2003', border='black', shield_kind='circle'):
    """Synthetic 488x680 flat card with realistic border width (3.2%) and distinct shield shape."""
    base = cv2.resize(synthetic_card(seed), (set_symbol.REF_W, set_symbol.REF_H), interpolation=cv2.INTER_CUBIC)
    # Paint outer border rim (matches real MTG border width, mostly trimmed by image_index.EDGE so white/black tie in phash)
    colors = {'black': (15, 15, 15), 'white': (240, 240, 240), 'gold': (195, 155, 55)}
    bc = colors[border]
    h, w = base.shape[:2]
    bw, bh = int(w * 0.032), int(h * 0.028)
    base[:bh, :] = bc
    base[h - bh:, :] = bc
    base[:, :bw] = bc
    base[:, w - bw:] = bc
    # Paint uniform neutral type-line bar background behind the shield box
    y0, y1, x0, x1 = set_symbol.SHIELD_BOX[frame]
    py0, py1, px0, px1 = int(h * y0), int(h * y1), int(w * x0), int(w * x1)
    base[py0 - 2:py1 + 2, px0 - 2:px1 + 2] = (190, 190, 190)
    cx, cy = (px0 + px1) // 2, (py0 + py1) // 2
    if shield_kind == 'circle':
        cv2.circle(base, (cx, cy), 10, (25, 25, 25), -1)
        cv2.circle(base, (cx, cy), 5, (225, 225, 225), -1)
    elif shield_kind == 'diamond':
        pts = np.array([[cx, cy - 11], [cx + 14, cy], [cx, cy + 11], [cx - 14, cy]], np.int32)
        cv2.fillPoly(base, [pts], (25, 25, 25))
        cv2.line(base, (cx - 9, cy), (cx + 9, cy), (235, 235, 235), 2)
    elif shield_kind == 'bars':
        for dx in (-9, 0, 9):
            cv2.rectangle(base, (cx + dx - 2, cy - 10), (cx + dx + 2, cy + 10), (25, 25, 25), -1)
    return base


class PureDecidePremodernTie(unittest.TestCase):
    """decide.decide_premodern_tie: pure, fail-closed tie-breaking rules"""

    def test_ineligible_cases_abstain(self):
        # Too few candidates
        self.assertEqual(decide.decide_premodern_tie({'candidates': [_cand('a', 0.7)]}, {})['reason'], 'too_few_candidates')
        # Below similarity floor
        pic_low = {'candidates': [_cand('a', 0.35), _cand('b', 0.34)]}
        self.assertEqual(decide.decide_premodern_tie(pic_low, {})['reason'], 'below_similarity_floor')
        # Not tied (clear lead >= 0.05)
        pic_clear = {'candidates': [_cand('a', 0.75), _cand('b', 0.68)]}
        self.assertEqual(decide.decide_premodern_tie(pic_clear, {})['reason'], 'not_tied')
        # Modern frame in tied pool
        pic_mod = {'candidates': [_cand('a', 0.72, frame='2003'), _cand('b', 0.71, frame='2015')]}
        self.assertEqual(decide.decide_premodern_tie(pic_mod, {})['reason'], 'not_premodern')
        # Mixed cards (different oracle_id)
        pic_mixed = {'candidates': [_cand('a', 0.72, oracle_id='o1'), _cand('b', 0.71, oracle_id='o2')]}
        self.assertEqual(decide.decide_premodern_tie(pic_mixed, {})['reason'], 'mixed_cards')

    def test_border_narrowing_never_auto_adds_alone_and_checks_conflicts(self):
        pic = {'candidates': [_cand('a', 0.72, set_code='4ed', number='10', border='white', frame='1993'),
                              _cand('b', 0.71, set_code='leg', number='20', border='black', frame='1993')]}
        # Border alone abstains (glare on a black border is unmeasured)
        alone = decide.decide_premodern_tie(pic, {'border': 'white'})
        self.assertEqual((alone['path'], alone['reason']), ('review', 'border_only'))
        # Border + agreeing bottom collector number resolves
        both = decide.decide_premodern_tie(pic, {'border': 'white', 'bottom_number': '10'})
        self.assertEqual((both['path'], both['source'], both['printing_id']), ('tiebreak', 'collector_number', 'a'))
        # Contradicting bottom collector number refuses
        conflict = decide.decide_premodern_tie(pic, {'border': 'white', 'bottom_number': '20'})
        self.assertEqual((conflict['path'], conflict['reason']), ('review', 'border_number_conflict'))
        # Border matching no candidate abstains
        mismatch = decide.decide_premodern_tie(pic, {'border': 'gold'})
        self.assertEqual((mismatch['path'], mismatch['reason']), ('review', 'border_mismatch'))

    def test_bottom_collector_number_decides_and_checks_shield_conflict(self):
        pic = {'candidates': [_cand('a', 0.72, set_code='mrd', number='201'),
                              _cand('b', 0.71, set_code='10e', number='332')]}
        res = decide.decide_premodern_tie(pic, {'border': 'black', 'bottom_number': '332'})
        self.assertEqual((res['path'], res['source'], res['printing_id']), ('tiebreak', 'collector_number', 'b'))
        # Distinct shields strongly favoring 'a' over 'b' -> conflict -> review
        conflict = decide.decide_premodern_tie(pic, {
            'border': 'black', 'bottom_number': '332',
            'shields': {'a': 0.80, 'b': 0.45}, 'shield_pair_max': 0.35, 'no_symbol_in_pool': False,
        })
        self.assertEqual((conflict['path'], conflict['reason']), ('review', 'number_shield_conflict'))
        # Number matching neither candidate -> review
        miss = decide.decide_premodern_tie(pic, {'border': 'black', 'bottom_number': '99'})
        self.assertEqual((miss['path'], miss['reason']), ('review', 'number_mismatch'))

    def test_shield_matching_and_guards(self):
        pic = {'candidates': [_cand('a', 0.72, set_code='5dn', number='10'),
                              _cand('b', 0.71, set_code='10e', number='20'),
                              _cand('c', 0.70, set_code='arc', number='30')]}
        # Clear shield win with distinct reference shields
        win = decide.decide_premodern_tie(pic, {
            'border': 'black', 'shields': {'a': 0.42, 'b': 0.78, 'c': 0.38},
            'shield_pair_max': 0.40, 'no_symbol_in_pool': False,
        })
        self.assertEqual((win['path'], win['source'], win['printing_id']), ('tiebreak', 'shield', 'b'))
        self.assertAlmostEqual(win['shield_score'], 0.78)
        self.assertAlmostEqual(win['shield_lead'], 0.36)
        # Same-symbol guard blocks identical shields (e.g. The List vs original)
        same = decide.decide_premodern_tie(pic, {
            'border': 'black', 'shields': {'a': 0.42, 'b': 0.78, 'c': 0.38},
            'shield_pair_max': 0.82, 'no_symbol_in_pool': False,
        })
        self.assertEqual((same['path'], same['reason']), ('review', 'same_symbol'))
        # No-symbol early set in pool abstains
        nosym = decide.decide_premodern_tie(pic, {
            'border': 'black', 'shields': {'a': 0.42, 'b': 0.78, 'c': 0.38},
            'shield_pair_max': 0.30, 'no_symbol_in_pool': True,
        })
        self.assertEqual((nosym['path'], nosym['reason']), ('review', 'no_symbol_set'))
        # Missing one candidate's shield abstains
        missing = decide.decide_premodern_tie(pic, {
            'border': 'black', 'shields': {'a': 0.42, 'b': 0.78},
            'shield_pair_max': 0.30, 'no_symbol_in_pool': False,
        })
        self.assertEqual((missing['path'], missing['reason']), ('review', 'missing_shields'))
        # Low shield score or low shield lead abstains
        low_s = decide.decide_premodern_tie(pic, {
            'border': 'black', 'shields': {'a': 0.25, 'b': 0.44, 'c': 0.20},
            'shield_pair_max': 0.30, 'no_symbol_in_pool': False,
        })
        self.assertEqual((low_s['path'], low_s['reason']), ('review', 'low_shield_score'))
        low_l = decide.decide_premodern_tie(pic, {
            'border': 'black', 'shields': {'a': 0.65, 'b': 0.72, 'c': 0.30},
            'shield_pair_max': 0.30, 'no_symbol_in_pool': False,
        })
        self.assertEqual((low_l['path'], low_l['reason']), ('review', 'low_shield_lead'))

    def test_inputs_are_not_mutated(self):
        pic = {'candidates': [_cand('a', 0.72, set_code='5dn'), _cand('b', 0.71, set_code='10e')]}
        tb = {'border': 'black', 'shields': {'a': 0.75, 'b': 0.40}, 'shield_pair_max': 0.35, 'no_symbol_in_pool': False}
        pic_copy, tb_copy = copy.deepcopy(pic), copy.deepcopy(tb)
        decide.decide_premodern_tie(pic, tb)
        self.assertEqual((pic, tb), (pic_copy, tb_copy))


class SetSymbolHelpers(unittest.TestCase):
    """core/set_symbol.py: border classifier, bottom parser, shield matcher, and ShieldIndex"""

    def test_classify_border(self):
        self.assertEqual(set_symbol.classify_border(_card_with_shield(1, border='black')), 'black')
        self.assertEqual(set_symbol.classify_border(_card_with_shield(1, border='white')), 'white')
        self.assertEqual(set_symbol.classify_border(_card_with_shield(1, border='gold')), 'gold')

    def test_parse_premodern_number(self):
        self.assertEqual(set_symbol.parse_premodern_number([line('TM & © 1993-2009 Wizards of the Coast 142/350', 20)]), '142')
        self.assertEqual(set_symbol.parse_premodern_number([line('007/249', 15)]), '7')
        # Power/toughness (not 3-digit total) is ignored
        self.assertEqual(set_symbol.parse_premodern_number([line('4/4', 15)]), '')

    def test_score_candidates_separates_distinct_shields_and_catches_identical_ones(self):
        c_circle = _card_with_shield(2, frame='2003', shield_kind='circle')
        c_bars = _card_with_shield(2, frame='2003', shield_kind='bars')
        patches = {
            'p1': set_symbol.extract_patch(c_circle, '2003'),
            'p2': set_symbol.extract_patch(c_bars, '2003'),
            'p3': set_symbol.extract_patch(c_circle, '2003'),  # identical shield to p1
        }
        query = degraded(c_bars)
        distinct = set_symbol.score_candidates(
            query,
            [{'id': 'p1', 'frame': '2003', 'set': 'mrd'}, {'id': 'p2', 'frame': '2003', 'set': '10e'}],
            patches.get,
        )
        self.assertFalse(distinct['no_symbol_in_pool'])
        self.assertGreater(distinct['shields']['p2'], 0.55)
        self.assertGreater(distinct['shields']['p2'] - distinct['shields']['p1'], 0.15)
        self.assertLess(distinct['shield_pair_max'], 0.72)

        identical = set_symbol.score_candidates(
            degraded(c_circle),
            [{'id': 'p1', 'frame': '2003', 'set': 'dka'}, {'id': 'p3', 'frame': '2003', 'set': 'plst'}],
            patches.get,
        )
        self.assertGreaterEqual(identical['shield_pair_max'], 0.90)

    def test_shield_index_roundtrip_and_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1 = set_symbol.extract_patch(_card_with_shield(1, '2003', shield_kind='circle'), '2003')
            p2 = set_symbol.extract_patch(_card_with_shield(2, '1997', shield_kind='diamond'), '1997')
            set_symbol.write(root, ['a', 'b'], [p1, p2], built='2026-12-01 00:00:00')
            loaded = set_symbol.ShieldIndex.load(root)
            self.assertIsNotNone(loaded)
            self.assertEqual(len(loaded), 2)
            self.assertTrue(np.array_equal(loaded.patch('a'), p1))
            self.assertTrue(np.array_equal(loaded.patch('b'), p2))
            self.assertIsNone(loaded.patch('missing'))
            # Corrupt binary file -> load refuses cleanly
            bin_file = next(root.glob('shields-*.bin'))
            raw = bytearray(bin_file.read_bytes())
            raw[0] ^= 0xFF
            bin_file.write_bytes(bytes(raw))
            self.assertIsNone(set_symbol.ShieldIndex.load(root))


class FakePremodernDb:
    def __init__(self, cards):
        self.cards = {c['id']: c for c in cards}

    def get_card_by_id(self, pid):
        return self.cards.get(pid)

    def cards_by_ids(self, pids):
        return {pid: self.cards[pid] for pid in pids if pid in self.cards}

    def get_card_by_set_number(self, set_code, number, exact=False):
        for c in self.cards.values():
            if (c.get('set_code') or '').lower() == (set_code or '').lower() and str(c.get('number')) == str(number):
                return c
        return None


class LiveReadPremodernTiebreak(unittest.TestCase):
    """End-to-end PrintingCheck.live_read on pre-modern ties"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pics = self.root / 'pics'
        self.pics.mkdir()
        self.idx_dir = self.root / 'index'

        # Unrelated filler cards so phash has a realistic background
        self.card_rows = []
        for i in range(4):
            img = _card_with_shield(10 + i, frame='2003', border='black', shield_kind='bars')
            cv2.imwrite(str(self.pics / f'fill{i}.jpg'), cv2.cvtColor(img, cv2.COLOR_RGB2BGR))
            self.card_rows.append({
                'id': f'fill{i}', 'name': f'Filler {i}', 'set_code': 'mrd', 'number': str(i + 1),
                'oracle_id': f'o-fill-{i}', 'finishes': ['nonfoil'], 'frame': '2003', 'border_color': 'black',
                'released_at': '2003-10-02',
            })

    def _build(self, extra_images, extra_cards, build_shields=True):
        all_cards = list(self.card_rows) + list(extra_cards)
        for pid, img in extra_images.items():
            cv2.imwrite(str(self.pics / f'{pid}.jpg'), cv2.cvtColor(img, cv2.COLOR_RGB2BGR))
        image_index.build([(c['id'], None) for c in all_cards], self.idx_dir, image_dir=self.pics, fetch=False, log=lambda m: None)
        if build_shields:
            set_symbol.build([(c['id'], c['frame']) for c in all_cards], self.idx_dir, image_dir=self.pics, log=lambda m: None)
        return printing_check.PrintingCheck(FakePremodernDb(all_cards), self.idx_dir, self.root / 'log.jsonl', 'off', 'off')

    def test_shield_breaks_same_art_premodern_tie_and_updates_reading_log(self):
        img_a = _card_with_shield(2, frame='2003', border='black', shield_kind='circle')
        img_b = _card_with_shield(2, frame='2003', border='black', shield_kind='bars')
        cards = [
            {'id': 'pa', 'name': 'Loxodon Warhammer', 'set_code': 'mrd', 'number': '201', 'oracle_id': 'o-lw',
             'finishes': ['nonfoil'], 'frame': '2003', 'border_color': 'black', 'released_at': '2003-10-02'},
            {'id': 'pb', 'name': 'Loxodon Warhammer', 'set_code': '10e', 'number': '332', 'oracle_id': 'o-lw',
             'finishes': ['nonfoil'], 'frame': '2003', 'border_color': 'black', 'released_at': '2007-07-13'},
        ]
        check = self._build({'pa': img_a, 'pb': img_b}, cards)
        # Off by default: allow_premodern_tiebreak defaults to False
        self.assertIsNone(check.live_read(degraded(img_a), None, None, accept_image_alone=True))
        # Enabled: shield resolves both printings and updates decision.path in the reading log
        log = reading_record.ReadingLog(self.root / 'reading.jsonl')
        rec = log.new()
        with reading_record.using(rec):
            r_a = check.live_read(degraded(img_a), None, None, accept_image_alone=True, allow_premodern_tiebreak=True)
        r_b = check.live_read(degraded(img_b), None, None, accept_image_alone=True, allow_premodern_tiebreak=True)
        self.assertIsNotNone(r_a)
        self.assertIsNotNone(r_b)
        self.assertEqual((r_a['path'], r_a['tiebreak_source'], r_a['card']['id']), ('tiebreak', 'shield', 'pa'))
        self.assertEqual((r_b['path'], r_b['tiebreak_source'], r_b['card']['id']), ('tiebreak', 'shield', 'pb'))
        self.assertEqual(rec.data['decision']['path'], 'tiebreak')
        self.assertEqual(rec.data['decision']['printing_id'], 'pa')
        self.assertEqual(rec.data['decision']['tiebreak_source'], 'shield')
        # With accept_image_alone=False (e.g. index incomplete): accept_printing refuses it
        self.assertIsNone(check.live_read(degraded(img_a), None, None, accept_image_alone=False, allow_premodern_tiebreak=True))

    def test_same_shield_reprint_abstains_instead_of_guessing(self):
        img_orig = _card_with_shield(3, frame='2003', border='black', shield_kind='circle')
        img_list = _card_with_shield(3, frame='2003', border='black', shield_kind='circle')
        cards = [
            {'id': 'dka1', 'name': 'Strangleroot Geist', 'set_code': 'dka', 'number': '127', 'oracle_id': 'o-sg',
             'finishes': ['nonfoil'], 'frame': '2003', 'border_color': 'black', 'released_at': '2012-02-03'},
            {'id': 'plst1', 'name': 'Strangleroot Geist', 'set_code': 'plst', 'number': 'DKA-127', 'oracle_id': 'o-sg',
             'finishes': ['nonfoil'], 'frame': '2003', 'border_color': 'black', 'released_at': '2020-09-25'},
        ]
        check = self._build({'dka1': img_orig, 'plst1': img_list}, cards)
        self.assertIsNone(check.live_read(degraded(img_orig), None, None, accept_image_alone=True, allow_premodern_tiebreak=True))
        # Even with OCR reading '127/158', plst #DKA-127 also prints 127 so it still abstains!
        reader = FakeReader([line('127/158', 30)])
        self.assertIsNone(check.live_read(degraded(img_list), None, reader, accept_image_alone=True, allow_premodern_tiebreak=True))

    def test_border_alone_abstains_without_second_signal(self):
        img_w = _card_with_shield(4, frame='1997', border='white', shield_kind='circle')
        img_b = _card_with_shield(4, frame='1997', border='black', shield_kind='circle')
        cards = [
            {'id': 'pw', 'name': 'Dark Ritual', 'set_code': '5ed', 'number': '154', 'oracle_id': 'o-dr',
             'finishes': ['nonfoil'], 'frame': '1997', 'border_color': 'white', 'released_at': '1997-03-24'},
            {'id': 'pb', 'name': 'Dark Ritual', 'set_code': 'tmp', 'number': '129', 'oracle_id': 'o-dr',
             'finishes': ['nonfoil'], 'frame': '1997', 'border_color': 'black', 'released_at': '1997-10-14'},
        ]
        check = self._build({'pw': img_w, 'pb': img_b}, cards, build_shields=False)
        self.assertIsNone(check.live_read(degraded(img_w), None, None, accept_image_alone=True, allow_premodern_tiebreak=True))
        self.assertIsNone(check.live_read(degraded(img_b), None, None, accept_image_alone=True, allow_premodern_tiebreak=True))

    def test_bottom_collector_number_breaks_tie_when_ocr_on(self):
        img_a = _card_with_shield(5, frame='2003', border='black', shield_kind='circle')
        img_b = _card_with_shield(5, frame='2003', border='black', shield_kind='circle')
        cards = [
            {'id': 'pa', 'name': 'Llanowar Elves', 'set_code': 'm10', 'number': '189', 'oracle_id': 'o-le',
             'finishes': ['nonfoil'], 'frame': '2003', 'border_color': 'black', 'released_at': '2009-07-17'},
            {'id': 'pb', 'name': 'Llanowar Elves', 'set_code': 'm11', 'number': '184', 'oracle_id': 'o-le',
             'finishes': ['nonfoil'], 'frame': '2003', 'border_color': 'black', 'released_at': '2010-07-16'},
        ]
        check = self._build({'pa': img_a, 'pb': img_b}, cards, build_shields=False)
        # FakeReader returns the bottom-right '184/249' line on the full-width bottom strip
        reader = FakeReader([line('© 1993-2010 Wizards of the Coast 184/249', 30)])
        reading = check.live_read(degraded(img_b), None, reader, accept_image_alone=True, allow_premodern_tiebreak=True)
        self.assertIsNotNone(reading)
        self.assertEqual((reading['path'], reading['tiebreak_source'], reading['card']['id']), ('tiebreak', 'collector_number', 'pb'))
        self.assertTrue(reading['needs_ocr'])

    def test_image_index_build_extracts_shields_when_frames_given(self):
        img_a = _card_with_shield(2, frame='2003', border='black', shield_kind='circle')
        cv2.imwrite(str(self.pics / 'p2003.jpg'), cv2.cvtColor(img_a, cv2.COLOR_RGB2BGR))
        out = self.root / 'auto_idx'
        image_index.build([('p2003', None)], out, image_dir=self.pics, fetch=False, log=lambda m: None, frames={'p2003': '2003'})
        loaded = set_symbol.ShieldIndex.load(out)
        self.assertIsNotNone(loaded)
        self.assertIsNotNone(loaded.patch('p2003'))


if __name__ == '__main__':
    unittest.main()
