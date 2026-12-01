#!/usr/bin/env python3
"""
Benchmark pre-modern tie-breaking with:
  1. Per-printing Scryfall shield comparison (edge + gray NCC with local shift search)
  2. Automatic same-symbol guard: if two tied candidates' own reference shields have
     high similarity (e.g. promo vs regular, The List vs original, WC gold-border vs original),
     the shield matcher knows their symbols are identical and refuses to pick between them!
  3. Border color check (white vs black vs gold border) from the outer rim.

Evaluates BOTH:
  - Real camera captures (eval.json) with same-art ties (ignoring bottom strip)
  - Degraded pre-modern (1993 / 1997 / 2003) same-art ties (n=500)
"""
import json
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'src'))
from card_scanner.core import image_index

HOME = Path.home() / '.cache' / 'mtg-image-match'
IMAGES = HOME / 'images'
CARD_DB = Path(__file__).resolve().parents[3] / 'data' / 'cards_database.db'
INDEX_DIR = Path(__file__).resolve().parents[3] / 'data' / 'image_index'

REF_W, REF_H = 488, 680

# Tight shield box per frame (y0, y1, x0, x1) on a 488x680 normalized card
SHIELD_BOX = {
    '1993': (0.548, 0.602, 0.822, 0.908),
    '1997': (0.548, 0.602, 0.822, 0.908),
    '2003': (0.562, 0.624, 0.822, 0.935),
    '2015': (0.556, 0.618, 0.822, 0.935),
}
SEARCH_PAD_Y = 0.030
SEARCH_PAD_X = 0.035
TPL_W, TPL_H = 48, 36

NO_SYMBOL_SETS = frozenset({
    'lea', 'leb', '2ed', '3ed', '4ed', '5ed', 'ced', 'cei', 'fbb', '4bb', 'sum',
})


def load_cards():
    conn = sqlite3.connect(f'file:{CARD_DB}?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        'SELECT id, name, oracle_id, set_code, collector_number, rarity, frame, border_color, released_at, type_line '
        'FROM cards'
    ).fetchall()
    conn.close()
    return {r['id']: dict(r) for r in rows}


def normalize_card(rgb):
    if rgb.shape[1] == REF_W and rgb.shape[0] == REF_H:
        return rgb
    return cv2.resize(rgb, (REF_W, REF_H), interpolation=cv2.INTER_AREA)


def crop_box(img, box):
    h, w = img.shape[:2]
    y0, y1, x0, x1 = box
    return img[max(0, int(h * y0)):min(h, int(h * y1)), max(0, int(w * x0)):min(w, int(w * x1))]


def to_edge_and_gray(rgb):
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)
    smooth = cv2.GaussianBlur(gray, (3, 3), 0)
    gx = cv2.Sobel(smooth, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(smooth, cv2.CV_32F, 0, 1, ksize=3)
    mag = np.sqrt(gx * gx + gy * gy)
    return gray, mag


def shield_template(ref_rgb, frame):
    norm = normalize_card(ref_rgb)
    patch = cv2.resize(crop_box(norm, SHIELD_BOX[frame]), (TPL_W, TPL_H), interpolation=cv2.INTER_AREA)
    return to_edge_and_gray(patch)


def shield_search_window(query_rgb, frame):
    y0, y1, x0, x1 = SHIELD_BOX[frame]
    search_box = (y0 - SEARCH_PAD_Y, y1 + SEARCH_PAD_Y, x0 - SEARCH_PAD_X, x1 + SEARCH_PAD_X)
    norm = normalize_card(query_rgb)
    box_w = (x1 - x0) * REF_W
    box_h = (y1 - y0) * REF_H
    win_rgb = crop_box(norm, search_box)
    win_w = max(TPL_W + 2, int(round(win_rgb.shape[1] * (TPL_W / box_w))))
    win_h = max(TPL_H + 2, int(round(win_rgb.shape[0] * (TPL_H / box_h))))
    return to_edge_and_gray(cv2.resize(win_rgb, (win_w, win_h), interpolation=cv2.INTER_AREA))


def match_pair(win_pair, tpl_pair):
    w_gray, w_edge = win_pair
    t_gray, t_edge = tpl_pair
    res_g = cv2.matchTemplate(w_gray, t_gray, cv2.TM_CCOEFF_NORMED)
    res_e = cv2.matchTemplate(w_edge, t_edge, cv2.TM_CCOEFF_NORMED)
    comb = 0.30 * res_g + 0.70 * res_e
    _, max_c, _, _ = cv2.minMaxLoc(comb)
    return float(res_e.max()), float(max_c)


def template_pair_similarity(tpl_a, tpl_b):
    """How similar two reference shields are to each other (with +-2 px alignment tolerance)."""
    # Pad tpl_a by 3 px and match tpl_b against it
    ag, ae = tpl_a
    bg, be = tpl_b
    pad = 3
    ag_p = cv2.copyMakeBorder(ag, pad, pad, pad, pad, cv2.BORDER_REPLICATE)
    ae_p = cv2.copyMakeBorder(ae, pad, pad, pad, pad, cv2.BORDER_REPLICATE)
    res_e = cv2.matchTemplate(ae_p, be, cv2.TM_CCOEFF_NORMED)
    res_g = cv2.matchTemplate(ag_p, bg, cv2.TM_CCOEFF_NORMED)
    return float(res_e.max()), float((0.30 * res_g + 0.70 * res_e).max())


def classify_border(rgb):
    """
    Classify the outer border rim of a flat card: 'white', 'black', 'gold', or 'unknown'.
    Samples 1.2%-2.8% inside top/left/right edges to avoid dark tray bleed on the very outer pixel.
    """
    norm = normalize_card(rgb)
    h, w = norm.shape[:2]
    strips = [
        norm[int(h * 0.012):int(h * 0.026), int(w * 0.15):int(w * 0.85)].reshape(-1, 3),
        norm[int(h * 0.15):int(h * 0.85), int(w * 0.014):int(w * 0.030)].reshape(-1, 3),
        norm[int(h * 0.15):int(h * 0.85), int(w * 0.970):int(w * 0.986)].reshape(-1, 3),
    ]
    rim = np.concatenate(strips, axis=0).astype(np.float32)
    r, g, b = np.median(rim[:, 0]), np.median(rim[:, 1]), np.median(rim[:, 2])
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    sat = (max(r, g, b) - min(r, g, b)) / max(max(r, g, b), 1.0)
    # Also check card interior brightness to calibrate under dim/bright lighting
    interior = norm[int(h * 0.10):int(h * 0.90), int(w * 0.10):int(w * 0.90)]
    p95 = float(np.percentile(cv2.cvtColor(interior, cv2.COLOR_RGB2GRAY), 95))
    rel_lum = lum / max(p95, 40.0)
    if rel_lum >= 0.78 and sat < 0.22:
        return 'white'
    if rel_lum <= 0.32 and sat < 0.35:
        return 'black'
    if 0.35 <= rel_lum <= 0.85 and r > g > b and (r - b) > 30 and sat >= 0.28:
        return 'gold'
    return 'unknown'


def degrade_camera(rgb, rng):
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


def read_rgb(path):
    bgr = cv2.imread(str(path), cv2.IMREAD_COLOR)
    return None if bgr is None else cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)


def run_tiebreak(query_rgb, candidates, ref_cache, use_border=True, same_symbol_max=0.72):
    """
    Attempt to break a tie among same-frame candidates using:
      1. Optional border filter (white / black / gold) when border is confidently detected
      2. Per-printing shield edge+gray NCC comparison, WITH same-symbol guard:
         if the winner's reference shield is too similar (>= same_symbol_max) to any other
         remaining candidate's reference shield, those candidates share a symbol -> abstain!
    Returns dict with: picked_id, score, lead, reason, remaining_count, border
    """
    border = classify_border(query_rgb) if use_border else 'unknown'
    pool = candidates
    border_filtered = False
    if border in ('white', 'black', 'gold'):
        matching = [c for c in pool if (c.get('border_color') or '').lower() == border]
        if 0 < len(matching) < len(pool):
            pool = matching
            border_filtered = True
            if len(pool) == 1:
                return {'picked_id': pool[0]['id'], 'score': 1.0, 'lead': 1.0, 'reason': 'border_unique',
                        'border': border, 'border_filtered': True}

    # Check if any remaining candidate is in a no-symbol early set
    if any((c.get('set_code') or '').lower() in NO_SYMBOL_SETS for c in pool):
        return {'picked_id': None, 'score': 0.0, 'lead': 0.0, 'reason': 'no_symbol_set',
                'border': border, 'border_filtered': border_filtered}

    frame = pool[0]['frame']
    if frame not in SHIELD_BOX or any(c['frame'] != frame for c in pool):
        return {'picked_id': None, 'score': 0.0, 'lead': 0.0, 'reason': 'mixed_frame',
                'border': border, 'border_filtered': border_filtered}

    tpls = {}
    for c in pool:
        pid = c['id']
        if pid not in ref_cache:
            rgb = read_rgb(IMAGES / f'{pid}.jpg')
            ref_cache[pid] = shield_template(rgb, frame) if rgb is not None else None
        if ref_cache[pid] is None:
            return {'picked_id': None, 'score': 0.0, 'lead': 0.0, 'reason': 'missing_ref',
                    'border': border, 'border_filtered': border_filtered}
        tpls[pid] = ref_cache[pid]

    win = shield_search_window(query_rgb, frame)
    scored = []
    for c in pool:
        edge_s, comb_s = match_pair(win, tpls[c['id']])
        scored.append((c['id'], c['set_code'], edge_s, comb_s))
    scored.sort(key=lambda x: x[3], reverse=True)
    best, second = scored[0], scored[1]

    # Same-symbol guard: check if best's reference shield is visually identical/too close to ANY other candidate in pool
    max_pair_sim = 0.0
    for other in scored[1:]:
        pe, pc = template_pair_similarity(tpls[best[0]], tpls[other[0]])
        max_pair_sim = max(max_pair_sim, pc)
    if max_pair_sim >= same_symbol_max:
        return {'picked_id': None, 'score': best[3], 'lead': best[3] - second[3],
                'reason': f'same_symbol({max_pair_sim:.2f})', 'border': border, 'border_filtered': border_filtered,
                'max_pair_sim': max_pair_sim}

    return {'picked_id': best[0], 'score': best[3], 'lead': best[3] - second[3],
            'edge_score': best[2], 'edge_lead': best[2] - second[2],
            'reason': 'shield', 'border': border, 'border_filtered': border_filtered,
            'max_pair_sim': max_pair_sim}


def benchmark_synthetic(cards, idx, n_samples=500):
    print('=== 1. Synthetic degraded pre-modern (1993/1997/2003) same-art ties (per-printing ref + same-symbol guard + border) ===')
    rng = np.random.default_rng(123)
    ref_cache = {}
    pre_rows = [i for i, pid in enumerate(idx.ids)
                if pid in cards and cards[pid]['frame'] in ('1993', '1997', '2003')]
    rng.shuffle(pre_rows)

    cases = []
    t0 = time.monotonic()
    for row in pre_rows:
        pid = idx.ids[row]
        c = cards[pid]
        dists = idx.distances(idx.hashes[row].tobytes())
        sims = image_index.similarity(dists)
        sims[row] = -2.0
        top10 = np.argpartition(sims, -10)[-10:]
        top10 = top10[np.argsort(sims[top10])[::-1]]
        tied = [c]
        for r in top10:
            if sims[r] < 0.75:
                break
            o = cards.get(idx.ids[r])
            if not o or o['oracle_id'] != c['oracle_id'] or o['frame'] != c['frame']:
                continue
            tied.append(o)
        if len(tied) < 2:
            continue
        rgb = read_rgb(IMAGES / f'{pid}.jpg')
        if rgb is None:
            continue
        query = degrade_camera(rgb, rng)
        res = run_tiebreak(query, tied, ref_cache, use_border=True, same_symbol_max=0.72)
        cases.append((pid, c, tied, res))
        if len(cases) >= n_samples:
            break

    print(f'Evaluated {len(cases)} tied pre-modern cards in {time.monotonic() - t0:.1f}s')
    reasons = defaultdict(int)
    for _, _, _, r in cases:
        k = r['reason'].split('(')[0]
        reasons[k] += 1
    print('  Outcomes before threshold:', dict(reasons))

    # Border-unique accuracy
    bu = [(pid, c, r) for pid, c, _, r in cases if r['reason'] == 'border_unique']
    if bu:
        bu_ok = sum(1 for pid, _, r in bu if r['picked_id'] == pid)
        print(f'  Border-unique alone: {bu_ok}/{len(bu)} ({100*bu_ok/len(bu):.1f}% acc)')

    # Shield + border combined across thresholds
    for min_score, min_lead in [(0.40, 0.08), (0.45, 0.10), (0.50, 0.12), (0.50, 0.15), (0.55, 0.15)]:
        decided = []
        for pid, c, tied, r in cases:
            if r['reason'] == 'border_unique':
                decided.append((pid, c, tied, r))
            elif r['reason'] == 'shield' and r['score'] >= min_score and r['lead'] >= min_lead:
                decided.append((pid, c, tied, r))
        right = sum(1 for pid, _, _, r in decided if r['picked_id'] == pid)
        wrong = len(decided) - right
        acc = 100 * right / len(decided) if decided else 0.0
        print(f'  score>={min_score:.2f} & lead>={min_lead:.2f}: decided {len(decided):3d}/{len(cases)} ({100*len(decided)/len(cases):4.1f}%), '
              f'right {right:3d}, wrong {wrong:2d} ({acc:5.1f}% acc)')
    # Inspect any remaining wrongs at (0.50, 0.12)
    wrongs = [(pid, c, r) for pid, c, _, r in cases
              if (r['reason'] == 'border_unique' or (r['reason'] == 'shield' and r['score'] >= 0.50 and r['lead'] >= 0.12))
              and r['picked_id'] != pid]
    if wrongs:
        print(f'  Wrongs at score>=0.50, lead>=0.12 ({len(wrongs)}):')
        for pid, c, r in wrongs[:12]:
            picked_c = cards[r['picked_id']]
            print(f"    {c['name']} ({c['frame']}): true={c['set_code']}({c['border_color']}) "
                  f"picked={picked_c['set_code']}({picked_c['border_color']}) "
                  f"reason={r['reason']} score={r['score']:.3f} lead={r['lead']:.3f} pair_sim={r.get('max_pair_sim', 0):.2f}")


def benchmark_real_camera(cards, idx, max_cases=300):
    print('\n=== 2. Real camera captures (eval.json) with same-art ties (per-printing ref + same-symbol guard, NO strip) ===')
    ev = json.loads((HOME / 'out' / 'eval.json').read_text())
    ref_cache = {}
    cases = []
    seen_truth = defaultdict(int)
    t0 = time.monotonic()
    for item in ev:
        pid = item.get('truth')
        c = cards.get(pid)
        if not c or c['frame'] not in SHIELD_BOX or seen_truth[pid] >= 5:
            continue
        row = idx.row(pid)
        if row is None:
            continue
        dists_ref = idx.distances(idx.hashes[row].tobytes())
        sims_ref = image_index.similarity(dists_ref)
        sims_ref[row] = -2.0
        top8 = np.argpartition(sims_ref, -8)[-8:]
        top8 = top8[np.argsort(sims_ref[top8])[::-1]]
        reprints = [cards[idx.ids[r]] for r in top8
                    if sims_ref[r] >= 0.72 and idx.ids[r] in cards
                    and cards[idx.ids[r]]['oracle_id'] == c['oracle_id']
                    and cards[idx.ids[r]]['set_code'] != c['set_code']
                    and cards[idx.ids[r]]['frame'] == c['frame']]
        if not reprints:
            continue
        rgb = read_rgb(item['path'])
        if rgb is None:
            continue
        d0 = idx.distances(image_index.hash_card(rgb))
        d1 = idx.distances(image_index.hash_card(cv2.rotate(rgb, cv2.ROTATE_180)))
        if d1.min() < d0.min():
            rgb = cv2.rotate(rgb, cv2.ROTATE_180)
        tied = [c] + reprints[:4]
        res = run_tiebreak(rgb, tied, ref_cache, use_border=True, same_symbol_max=0.72)
        cases.append((pid, c, tied, res))
        seen_truth[pid] += 1
        if len(cases) >= max_cases:
            break

    print(f'Evaluated {len(cases)} real-camera tied cards in {time.monotonic() - t0:.1f}s')
    reasons = defaultdict(int)
    for _, _, _, r in cases:
        reasons[r['reason'].split('(')[0]] += 1
    print('  Outcomes before threshold:', dict(reasons))
    for min_score, min_lead in [(0.40, 0.08), (0.45, 0.10), (0.50, 0.12), (0.50, 0.15), (0.55, 0.15)]:
        decided = [(pid, c, r) for pid, c, _, r in cases
                   if r['reason'] == 'border_unique' or (r['reason'] == 'shield' and r['score'] >= min_score and r['lead'] >= min_lead)]
        right = sum(1 for pid, _, r in decided if r['picked_id'] == pid)
        wrong = len(decided) - right
        acc = 100 * right / len(decided) if decided else 0.0
        print(f'  score>={min_score:.2f} & lead>={min_lead:.2f}: decided {len(decided):3d}/{len(cases)} ({100*len(decided)/len(cases):4.1f}%), '
              f'right {right:3d}, wrong {wrong:2d} ({acc:5.1f}% acc)')
    wrongs = [(pid, c, r) for pid, c, _, r in cases
              if (r['reason'] == 'border_unique' or (r['reason'] == 'shield' and r['score'] >= 0.45 and r['lead'] >= 0.10))
              and r['picked_id'] != pid]
    if wrongs:
        print(f'  Real-camera wrongs at score>=0.45, lead>=0.10 ({len(wrongs)}):')
        for pid, c, r in wrongs[:12]:
            picked_c = cards[r['picked_id']]
            print(f"    {c['name']}: true={c['set_code']} picked={picked_c['set_code']} "
                  f"reason={r['reason']} score={r['score']:.3f} lead={r['lead']:.3f} pair_sim={r.get('max_pair_sim', 0):.2f}")


if __name__ == '__main__':
    cards = load_cards()
    idx = image_index.ImageIndex.load(INDEX_DIR)
    benchmark_synthetic(cards, idx, n_samples=500)
    benchmark_real_camera(cards, idx, max_cases=300)
