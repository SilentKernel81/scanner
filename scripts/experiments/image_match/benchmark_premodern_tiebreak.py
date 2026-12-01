#!/usr/bin/env python3
"""
Benchmark the SHIPPED pre-modern tie-breaking code (core/set_symbol.py, core/reading/decide.py,
and core/printing_check.py:PrintingCheck.live_read) on synthetic degraded 1993 / 1997 / 2003
same-art reprint printings from the local Scryfall cache.

Nothing here duplicates the shipped matcher or thresholds: every score, guard, and decision comes
directly from the shipped 32x24 ShieldIndex, set_symbol, decide_premodern_tie, accept_printing,
and PrintingCheck.live_read.

What this measures:
  1. End-to-end PrintingCheck.live_read(..., accept_image_alone=True, allow_premodern_tiebreak=True)
     with OCR OFF (shield + border narrowing only) on 500 degraded pre-modern reprint printings.
  2. Optional (--ocr): same end-to-end live_read with the real light-ocr reader (bottom N/NNN +
     shield + border narrowing) on 150 degraded 1998-2014 reprint printings.

What this does NOT measure:
  - Real physical camera captures of 1993 / 1997 / 2003 cards (eval.json holds only 3 of them).
"""
import argparse
import json
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'src'))

from card_scanner.core import card_ocr, image_index, printing_check, set_symbol  # noqa: E402
from card_scanner.core.reading import record as reading_record  # noqa: E402

HOME = Path.home() / '.cache' / 'mtg-image-match'
IMAGES = HOME / 'images'
CARD_DB = ROOT / 'data' / 'cards_database.db'
INDEX_DIR = ROOT / 'data' / 'image_index'


class ReadOnlyDb:
    """Read-only SQLite adapter matching CardDatabase's read methods (never writes to data/)."""

    def __init__(self, db_path):
        self.conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
        self.conn.row_factory = sqlite3.Row

    @staticmethod
    def _fmt(row):
        if not row:
            return None
        return {
            'id': row['id'], 'name': row['name'], 'flavor_name': row['flavor_name'],
            'set_code': row['set_code'], 'set': row['set_name'], 'number': row['collector_number'],
            'rarity': row['rarity'], 'oracle_id': row['oracle_id'], 'frame': row['frame'],
            'border_color': row['border_color'], 'released_at': row['released_at'],
            'finishes': json.loads(row['finishes']) if row['finishes'] else [],
        }

    def get_card_by_id(self, pid):
        return self._fmt(self.conn.execute('SELECT * FROM cards WHERE id = ?', (pid,)).fetchone())

    def cards_by_ids(self, pids):
        ids = list(dict.fromkeys(pids))
        if not ids:
            return {}
        marks = ','.join('?' * len(ids))
        return {r['id']: self._fmt(r) for r in self.conn.execute(f'SELECT * FROM cards WHERE id IN ({marks})', ids)}

    def get_card_by_set_number(self, sc, num, exact=False):
        return self._fmt(
            self.conn.execute('SELECT * FROM cards WHERE lower(set_code) = lower(?) AND collector_number = ?', (sc, num)).fetchone()
        )


def degrade_camera(rgb, rng):
    """Simulate camera capture jitter: slight perspective warp, blur, contrast/glare wash, JPEG noise."""
    h, w = rgb.shape[:2]
    dx0, dx1 = int(rng.uniform(-0.018, 0.018) * w), int(rng.uniform(-0.018, 0.018) * w)
    dy0, dy1 = int(rng.uniform(-0.018, 0.018) * h), int(rng.uniform(-0.018, 0.018) * h)
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    dst = np.float32([[dx0, dy0], [w + dx1, dy0 + rng.uniform(-4, 4)],
                      [w + dx1 + rng.uniform(-4, 4), h + dy1], [dx0 + rng.uniform(-4, 4), h + dy1]])
    out = cv2.warpPerspective(rgb, cv2.getPerspectiveTransform(src, dst), (w, h), borderMode=cv2.BORDER_REPLICATE)
    if rng.random() < 0.8:
        out = cv2.GaussianBlur(out, (0, 0), rng.uniform(0.6, 1.8))
    f = out.astype(np.float32) * rng.uniform(0.75, 1.15) + rng.uniform(-25, 25)
    if rng.random() < 0.35:
        gx, gy = rng.uniform(0.5, 0.95) * w, rng.uniform(0.4, 0.75) * h
        rad = rng.uniform(0.15, 0.35) * w
        yy, xx = np.ogrid[:h, :w]
        f += np.exp(-((xx - gx) ** 2 + (yy - gy) ** 2) / (2 * rad * rad))[..., None] * rng.uniform(25, 80)
    out = np.clip(f, 0, 255).astype(np.uint8)
    ok, buf = cv2.imencode('.jpg', cv2.cvtColor(out, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, int(rng.integers(55, 88))])
    if ok:
        out = cv2.cvtColor(cv2.imdecode(buf, cv2.IMREAD_COLOR), cv2.COLOR_BGR2RGB)
    return out


def run_live_read_benchmark(db, check, n_samples=500, ocr=None, min_release='', seed=123):
    idx = check.index()
    shields = check.shields()
    assert idx is not None, f"Image index missing in {INDEX_DIR}"
    assert shields is not None, f"Shield index missing in {INDEX_DIR} (run scripts/build_shield_index.py)"

    rows = db.conn.execute(
        "SELECT id, name, oracle_id, set_code, collector_number, frame, released_at FROM cards "
        "WHERE frame IN ('1993', '1997', '2003')"
    ).fetchall()
    meta = {r['id']: dict(r) for r in rows}
    candidates = [
        i for i, pid in enumerate(idx.ids)
        if pid in meta and (not min_release or (meta[pid]['released_at'] or '') >= min_release)
    ]
    rng = np.random.default_rng(seed)
    rng.shuffle(candidates)

    log = reading_record.ReadingLog('/tmp/benchmark_premodern_tiebreak.jsonl')
    evaluated = 0
    img_ok = img_wrong = tb_ok = tb_wrong = review = 0
    tb_sources = Counter()
    tb_abstain = Counter()
    wrongs = []
    t0 = time.monotonic()

    for row in candidates:
        pid = idx.ids[row]
        c = meta[pid]
        # Only sample cards that have at least one close same-card pre-modern reprint in phash_rgb_v1
        sims = image_index.similarity(idx.distances(idx.hashes[row].tobytes()))
        sims[row] = -2.0
        top5 = np.argpartition(sims, -5)[-5:]
        if not any(sims[r] >= 0.78 and idx.ids[r] in meta and meta[idx.ids[r]]['oracle_id'] == c['oracle_id'] for r in top5):
            continue
        p = IMAGES / f'{pid}.jpg'
        if not p.exists():
            continue
        bgr = cv2.imread(str(p), cv2.IMREAD_COLOR)
        if bgr is None:
            continue
        query = degrade_camera(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), rng)
        rec = log.new()
        with reading_record.using(rec):
            res = check.live_read(query, None, ocr, accept_image_alone=True, allow_premodern_tiebreak=True)
        evaluated += 1
        if res is None:
            review += 1
            pt = rec.data.get('premodern_tie')
            if pt:
                tb_abstain[pt.get('reason') or 'refused'] += 1
            elif rec.data.get('refused'):
                tb_abstain[f"guard:{rec.data['refused']}"] += 1
            else:
                tb_abstain['ineligible'] += 1
        elif res['path'] == 'tiebreak':
            src = res['tiebreak_source']
            tb_sources[src] += 1
            if res['card']['id'] == pid:
                tb_ok += 1
            else:
                tb_wrong += 1
                wrongs.append((c['name'], c['set_code'], c['collector_number'],
                               res['card']['set_code'], res['card']['number'], src, rec.data.get('premodern_tie')))
        else:
            if res['card']['id'] == pid:
                img_ok += 1
            else:
                img_wrong += 1
        if evaluated >= n_samples:
            break

    elapsed = time.monotonic() - t0
    label = 'OCR ON (real light-ocr)' if ocr is not None else 'OCR OFF (shield + border narrowing)'
    print(f'\n=== Shipped live_read on {evaluated} degraded pre-modern reprints ({label}, {elapsed:.1f}s) ===')
    print(f'  Rule A2 image alone: {img_ok} right, {img_wrong} wrong')
    print(f'  Pre-modern tiebreak: {tb_ok} right, {tb_wrong} wrong (sources={dict(tb_sources)})')
    print(f'  Abstained to review: {review} (reasons={dict(tb_abstain)})')
    for w in wrongs[:10]:
        print(f'  WRONG: {w[0]} true=[{w[1]} #{w[2]}] picked=[{w[3]} #{w[4]}] src={w[5]} detail={w[6]}')


def main():
    parser = argparse.ArgumentParser(description='Benchmark shipped pre-modern tie-breaking')
    parser.add_argument('--samples', type=int, default=500)
    parser.add_argument('--ocr', action='store_true', help='Also run with real light-ocr on 1998-2014 reprints')
    parser.add_argument('--ocr-samples', type=int, default=150)
    args = parser.parse_args()

    db = ReadOnlyDb(CARD_DB)
    check = printing_check.PrintingCheck(db, INDEX_DIR, '/tmp/benchmark_pc.jsonl', 'off', 'off')
    run_live_read_benchmark(db, check, n_samples=args.samples, ocr=None)
    if args.ocr:
        ocr = card_ocr.CardOcr()
        try:
            run_live_read_benchmark(db, check, n_samples=args.ocr_samples, ocr=ocr, min_release='1998-06-01', seed=321)
        finally:
            ocr.stop()


if __name__ == '__main__':
    main()
