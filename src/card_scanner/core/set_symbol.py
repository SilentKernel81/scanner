# set_symbol.py
# Pre-modern tie-breaking visual cues: the set symbol ("collection shield") beside the type line,
# outer border color (white / black / gold), and full-width bottom strip for 1998-2014 collector numbers.
#
# Why it exists: pre-2015 cards (1993 / 1997 / 2003 frames) have no bottom-left 3-letter set code,
# so same-art reprints tie in whole-card perceptual hashing (phash_rgb_v1). Comparing the capture's
# shield region against per-printing reference patches (32 x 24 uint8 grayscale = 768 bytes/printing)
# with a reference-to-reference same-symbol guard separates distinct-symbol reprints cleanly while
# abstaining whenever two candidates share the same symbol (The List, promos, gold-border WC decks,
# or no-symbol early sets).
#
# Measured on the SHIPPED code (scripts/experiments/image_match/benchmark_premodern_tiebreak.py, 2026-12-01,
# 32 x 24 ShieldIndex + decide_premodern_tie + accept_printing + PrintingCheck.live_read):
#   - 500 degraded pre-modern (1993/1997/2003) reprints, OCR OFF (shield + border narrowing):
#       Rule A2 image alone: 132 right, 0 wrong; pre-modern tiebreak: 90 right, 0 wrong (shield: 90);
#       abstained to review: 278.
#   - 150 degraded 1998-2014 reprints, OCR ON (real light-ocr, bottom N/NNN + shield + border narrowing):
#       Rule A2 image alone: 40 right, 0 wrong; pre-modern tiebreak: 37 right, 0 wrong (shield: 25,
#       collector_number: 12); abstained to review: 73.
#   - 98 real webcam captures (2026-12-01, standalone): 2/2 distinct-shield tiebreaks matched owner
#       review picks (Giant Growth m14 #174, Overrun m12 #186; 0 wrong); M10-M14 Core Set ties safely
#       abstained via same_symbol; ~7 px bottom N/NNN text was unread by light-ocr at ~1000 px.
# NOT measured: large real-camera pre-modern set (especially 1993 / 1997 frames).

import contextlib
import hashlib
import json
import logging
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

import cv2
import numpy as np

from card_scanner.core import foil_marker

logger = logging.getLogger('ai')

DESCRIPTOR = 'shield_gray_v1'
MANIFEST = 'shields_manifest.json'
PATCH_W, PATCH_H = 32, 24
PATCH_BYTES = PATCH_W * PATCH_H        # 768 bytes per printing
REF_W, REF_H = 488, 680                # Scryfall 'normal' card dimensions (aspect 63:88)

PREMODERN_FRAMES = frozenset({'1993', '1997', '2003'})

# Tight set-symbol bounding box (y0, y1, x0, x1) as fractions of the flat card, measured from
# same-art Scryfall difference maps per frame.
SHIELD_BOX = {
    '1993': (0.548, 0.602, 0.822, 0.908),
    '1997': (0.548, 0.602, 0.822, 0.908),
    '2003': (0.562, 0.624, 0.822, 0.935),
}
# Search window padding around SHIELD_BOX on the query capture (absorbs warp / crop jitter)
SEARCH_PAD_Y = 0.030
SEARCH_PAD_X = 0.035

# Combined template-matching weights (edge magnitude dominates to resist glare & rarity color fills)
GRAY_WEIGHT = 0.30
EDGE_WEIGHT = 0.70

# Early sets that print no set symbol beside the type line (verified by shield-box edge energy on
# Scryfall images): never resolved by shield matching. Note: ren (Renaissance) and rin (Rinascimento)
# DO print the original expansion symbols (arn/atq/leg/drk) and are caught by template_pair_similarity
# (measured 0.948-0.967 between ren/rin and original sets).
NO_SYMBOL_SETS = frozenset({
    'lea', 'leb', '2ed', '3ed', '4ed', '5ed', 'ced', 'cei', 'fbb', '4bb', 'sum',
    'itp', 'rqs', 's00', '30a',
})

# Full-width bottom strip for pre-modern collector numbers ("142/350" sits bottom-center/right on 1997/2003 frames)
BOTTOM_STRIP = (0.86, 1.0, 0.0, 1.0)
_PREMODERN_NUMBER_OF_TOTAL = re.compile(r'(?<!\d)(\d{1,3})\s*/\s*(\d{3})(?!\d)')


# ---------------------------------------------------------------------------------------------
# Image helpers (shield patch, template matching, border color, full-width bottom strip)
# ---------------------------------------------------------------------------------------------

def normalize_card(rgb):
    """Resize a flat card RGB image to REF_W x REF_H."""
    if rgb.shape[1] == REF_W and rgb.shape[0] == REF_H:
        return rgb
    return cv2.resize(rgb, (REF_W, REF_H), interpolation=cv2.INTER_AREA)


def _crop_box(img, box):
    h, w = img.shape[:2]
    y0, y1, x0, x1 = box
    return img[max(0, int(h * y0)):min(h, int(h * y1)), max(0, int(w * x0)):min(w, int(w * x1))]


def _gray_and_edge(gray_u8):
    """(float32 gray, float32 Sobel gradient magnitude) from a uint8 grayscale array."""
    gray = gray_u8.astype(np.float32)
    smooth = cv2.GaussianBlur(gray, (3, 3), 0)
    gx = cv2.Sobel(smooth, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(smooth, cv2.CV_32F, 0, 1, ksize=3)
    return gray, np.sqrt(gx * gx + gy * gy)


def extract_patch(rgb, frame):
    """
    Extract the (PATCH_H, PATCH_W) uint8 grayscale set-symbol patch of a flat card for `frame`.
    Returns None if `rgb` is invalid or `frame` has no known SHIELD_BOX.
    """
    box = SHIELD_BOX.get(frame)
    if box is None or rgb is None or min(rgb.shape[:2]) < 16:
        return None
    norm = normalize_card(rgb)
    crop = _crop_box(norm, box)
    if crop.size == 0:
        return None
    if crop.ndim == 3:
        crop = cv2.cvtColor(crop, cv2.COLOR_RGB2GRAY)
    return cv2.resize(crop, (PATCH_W, PATCH_H), interpolation=cv2.INTER_AREA)


def _search_window(query_rgb, frame):
    """Padded search window around SHIELD_BOX on `query_rgb`, scaled identically to PATCH_W x PATCH_H."""
    y0, y1, x0, x1 = SHIELD_BOX[frame]
    search_box = (y0 - SEARCH_PAD_Y, y1 + SEARCH_PAD_Y, x0 - SEARCH_PAD_X, x1 + SEARCH_PAD_X)
    norm = normalize_card(query_rgb)
    win = _crop_box(norm, search_box)
    if win.size == 0:
        return None
    if win.ndim == 3:
        win = cv2.cvtColor(win, cv2.COLOR_RGB2GRAY)
    box_w = (x1 - x0) * REF_W
    box_h = (y1 - y0) * REF_H
    win_w = max(PATCH_W + 2, int(round(win.shape[1] * (PATCH_W / box_w))))
    win_h = max(PATCH_H + 2, int(round(win.shape[0] * (PATCH_H / box_h))))
    scaled = cv2.resize(win, (win_w, win_h), interpolation=cv2.INTER_AREA)
    return _gray_and_edge(scaled)


def _match_ge(win_ge, tpl_ge):
    """Max combined NCC (GRAY_WEIGHT * gray + EDGE_WEIGHT * edge) evaluated at the same spatial offset."""
    w_gray, w_edge = win_ge
    t_gray, t_edge = tpl_ge
    # Guard against flat zero-variance templates or windows (OpenCV TM_CCOEFF_NORMED can yield NaN/0)
    if float(t_gray.std()) < 1e-4 or float(t_edge.std()) < 1e-4:
        return 0.0
    if float(w_gray.std()) < 1e-4 or float(w_edge.std()) < 1e-4:
        return 0.0
    res_g = cv2.matchTemplate(w_gray, t_gray, cv2.TM_CCOEFF_NORMED)
    res_e = cv2.matchTemplate(w_edge, t_edge, cv2.TM_CCOEFF_NORMED)
    comb = GRAY_WEIGHT * res_g + EDGE_WEIGHT * res_e
    score = float(comb.max())
    return score if np.isfinite(score) else 0.0


def match_shield(query_rgb, frame, template_patch):
    """Combined gray+edge NCC score (-1..1) of `template_patch` inside `query_rgb`'s shield search window."""
    if frame not in SHIELD_BOX or query_rgb is None or template_patch is None:
        return 0.0
    win_ge = _search_window(query_rgb, frame)
    if win_ge is None:
        return 0.0
    return _match_ge(win_ge, _gray_and_edge(template_patch))


def template_pair_similarity(patch_a, patch_b, pad=2):
    """
    How similar two reference shield patches are to each other (with +-`pad` px shift tolerance).
    Trims the outer 4 px border first so identical horizontal type-line frame bars do not inflate
    the score between distinct symbols (measured on 1,064 pre-modern pairs: diff-symbol median drops
    from 0.643 to 0.363 while same-symbol stays 0.995 and M11/M12/M13/M14 look-alikes stay >= 0.90).
    """
    if patch_a is None or patch_b is None:
        return 1.0
    if patch_a.shape[0] >= 16 and patch_a.shape[1] >= 16 and patch_b.shape[0] >= 16 and patch_b.shape[1] >= 16:
        patch_a = patch_a[4:-4, 4:-4]
        patch_b = patch_b[4:-4, 4:-4]
    ag, ae = _gray_and_edge(patch_a)
    bg, be = _gray_and_edge(patch_b)
    ag_p = cv2.copyMakeBorder(ag, pad, pad, pad, pad, cv2.BORDER_REPLICATE)
    ae_p = cv2.copyMakeBorder(ae, pad, pad, pad, pad, cv2.BORDER_REPLICATE)
    return _match_ge((ag_p, ae_p), (bg, be))


def score_candidates(query_rgb, candidates, patch_for):
    """
    Score all tied candidates' reference shields against `query_rgb`.
    candidates: list of candidate dicts with 'id', 'frame', and 'set' (or 'set_code').
    patch_for: callable(printing_id) -> (PATCH_H, PATCH_W) uint8 patch or None.
    Returns {'shields': {id: float}, 'shield_pair_max': float | None, 'no_symbol_in_pool': bool}.
    """
    no_symbol = any((c.get('set') or c.get('set_code') or '').lower() in NO_SYMBOL_SETS for c in candidates)
    if no_symbol or len(candidates) < 2 or query_rgb is None:
        return {'shields': {}, 'shield_pair_max': None, 'no_symbol_in_pool': no_symbol}
    frame = candidates[0].get('frame')
    if frame not in SHIELD_BOX or any(c.get('frame') != frame for c in candidates):
        return {'shields': {}, 'shield_pair_max': None, 'no_symbol_in_pool': False}

    patches = {}
    for cand in candidates:
        pid = cand['id']
        patch = patch_for(pid)
        if patch is None:
            return {'shields': {}, 'shield_pair_max': None, 'no_symbol_in_pool': False}
        patches[pid] = patch

    win_ge = _search_window(query_rgb, frame)
    if win_ge is None:
        return {'shields': {}, 'shield_pair_max': None, 'no_symbol_in_pool': False}

    scores = {}
    for cand in candidates:
        pid = cand['id']
        scores[pid] = _match_ge(win_ge, _gray_and_edge(patches[pid]))

    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    best_id = ranked[0][0]
    pair_max = max(template_pair_similarity(patches[best_id], patches[other_id]) for other_id, _ in ranked[1:])
    return {'shields': scores, 'shield_pair_max': float(pair_max), 'no_symbol_in_pool': False}


def classify_border(rgb):
    """
    Classify the outer border color of a flat card: 'white', 'black', 'gold', or 'unknown'.
    Samples 1.2%-3.0% inside the top, left and right rims (avoiding the outermost pixel where a
    dark tray can bleed in) and calibrates luminance against the card interior's 95th percentile.
    """
    if rgb is None or rgb.ndim != 3 or min(rgb.shape[:2]) < 32:
        return 'unknown'
    norm = normalize_card(rgb)
    h, w = norm.shape[:2]
    strips = [
        norm[int(h * 0.012):int(h * 0.026), int(w * 0.15):int(w * 0.85)].reshape(-1, 3),
        norm[int(h * 0.15):int(h * 0.85), int(w * 0.014):int(w * 0.030)].reshape(-1, 3),
        norm[int(h * 0.15):int(h * 0.85), int(w * 0.970):int(w * 0.986)].reshape(-1, 3),
    ]
    rim = np.concatenate(strips, axis=0).astype(np.float32)
    r, g, b = float(np.median(rim[:, 0])), float(np.median(rim[:, 1])), float(np.median(rim[:, 2]))
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    peak_c = max(r, g, b)
    sat = (peak_c - min(r, g, b)) / max(peak_c, 1.0)
    interior = norm[int(h * 0.10):int(h * 0.90), int(w * 0.10):int(w * 0.90)]
    p95 = float(np.percentile(cv2.cvtColor(interior, cv2.COLOR_RGB2GRAY), 95))
    rel_lum = lum / max(p95, 40.0)
    if rel_lum >= 0.78 and sat < 0.22:
        return 'white'
    if rel_lum <= 0.32 and sat < 0.35:
        return 'black'
    if 0.35 <= rel_lum <= 0.85 and r > g > b and (r - b) > 30.0 and sat >= 0.28:
        return 'gold'
    return 'unknown'


def bottom_strip_of(card_rgb):
    """Full-width bottom strip of a flat card (RGB), enlarged when the card image is small."""
    height, width = card_rgb.shape[:2]
    y0, y1, x0, x1 = BOTTOM_STRIP
    strip = card_rgb[int(height * y0):int(height * y1), int(width * x0):int(width * x1)]
    scale = max(1.0, foil_marker.STRIP_CARD_HEIGHT / height)
    if scale == 1.0:
        return strip
    return cv2.resize(strip, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)


def parse_premodern_number(lines):
    """
    Extract a pre-modern collector number from full-width bottom OCR lines ("142/350" -> "142").
    Only matches numbers paired with a 3-digit set total (never matches creature power/toughness).
    """
    if not lines:
        return ''
    for line in sorted(lines, key=lambda l: l['box'][0][1]):
        text = (line.get('text') or '').strip()
        match = _PREMODERN_NUMBER_OF_TOTAL.search(text)
        if match:
            num = match.group(1).lstrip('0') or '0'
            return num
    return ''


def read_bottom_number(ocr, card_rgb):
    """Read a pre-modern 'number/total' collector number from the full-width bottom strip, or ''."""
    if ocr is None or card_rgb is None or min(card_rgb.shape[:2]) < 16:
        return ''
    lines = ocr.read_lines(bottom_strip_of(card_rgb))
    return parse_premodern_number(lines) if lines else ''


# ---------------------------------------------------------------------------------------------
# Shield sidecar index (data/image_index/shields_manifest.json + shields-<gen>.bin + ids)
# ---------------------------------------------------------------------------------------------

class ShieldIndex:
    """Per-printing 32x24 uint8 grayscale shield patches in memory (~26 MB for all pre-2015 printings)."""

    def __init__(self, ids, patches, built=None):
        self.ids = ids
        self.patches = patches          # (N, PATCH_H, PATCH_W) uint8
        self.built = built
        self._row = {printing: n for n, printing in enumerate(ids)}

    def __len__(self):
        return len(self.ids)

    def patch(self, printing_id):
        """(PATCH_H, PATCH_W) uint8 shield patch for `printing_id`, or None."""
        row = self._row.get(printing_id)
        return None if row is None else self.patches[row]

    @classmethod
    def load(cls, directory):
        """Load and checksum-verify the shield index in `directory`, or return None if absent/damaged."""
        directory = Path(directory)
        try:
            manifest = json.loads((directory / MANIFEST).read_text())
            names = manifest['ids'], manifest['patches']
            if any(Path(name).name != name for name in names):
                return None
            ids_bytes = (directory / names[0]).read_bytes()
            patches_bytes = (directory / names[1]).read_bytes()
        except (OSError, ValueError, KeyError, TypeError):
            return None
        ids = ids_bytes.decode(errors='replace').split()
        if (manifest.get('descriptor') != DESCRIPTOR
                or manifest.get('width') != PATCH_W or manifest.get('height') != PATCH_H
                or manifest.get('count') != len(ids)
                or len(patches_bytes) != len(ids) * PATCH_BYTES
                or manifest.get('ids_sha256') != hashlib.sha256(ids_bytes).hexdigest()
                or manifest.get('patches_sha256') != hashlib.sha256(patches_bytes).hexdigest()):
            logger.warning(f"Shield index in {directory} is not usable - continuing without shield tie-breaking")
            return None
        patches = np.frombuffer(patches_bytes, np.uint8).reshape(-1, PATCH_H, PATCH_W)
        return cls(ids, patches, manifest.get('built'))


@contextlib.contextmanager
def _lock(directory, name):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        yield
        return
    with open(directory / name, 'a+b') as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _write_atomic(path, data):
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write(directory, ids, patches, built=None):
    """
    Publish a new generation of the shield index atomically (ids + patches written first, then
    shields_manifest.json renamed once). Keeps the previous generation until the next write.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    if len(ids) != len(patches):
        raise ValueError("ids and patches count mismatch")
    ids_bytes = ('\n'.join(ids) + ('\n' if ids else '')).encode('ascii')
    if patches:
        arr = np.ascontiguousarray(np.stack(patches, axis=0), dtype=np.uint8)
        if arr.shape != (len(ids), PATCH_H, PATCH_W):
            raise ValueError(f"Expected patch shape ({len(ids)}, {PATCH_H}, {PATCH_W}), got {arr.shape}")
        patches_bytes = arr.tobytes()
    else:
        patches_bytes = b''

    generation = f"{int(time.time())}-{uuid.uuid4().hex[:8]}"
    ids_name = f"shields_ids-{generation}.txt"
    patches_name = f"shields-{generation}.bin"
    manifest = {
        'descriptor': DESCRIPTOR,
        'width': PATCH_W,
        'height': PATCH_H,
        'count': len(ids),
        'built': built or time.strftime('%Y-%m-%d %H:%M:%S'),
        'generation': generation,
        'ids': ids_name,
        'patches': patches_name,
        'ids_sha256': hashlib.sha256(ids_bytes).hexdigest(),
        'patches_sha256': hashlib.sha256(patches_bytes).hexdigest(),
    }
    with _lock(directory, '.shields_publishing'):
        prev_keep = set()
        try:
            prev = json.loads((directory / MANIFEST).read_text())
            prev_keep.update((prev.get('ids'), prev.get('patches')))
        except (OSError, ValueError, TypeError):
            pass
        _write_atomic(directory / ids_name, ids_bytes)
        _write_atomic(directory / patches_name, patches_bytes)
        _write_atomic(directory / MANIFEST, json.dumps(manifest, indent=1).encode('utf-8'))
        keep = {ids_name, patches_name} | prev_keep
        for pattern in ('shields_ids-*.txt', 'shields-*.bin'):
            for existing in directory.glob(pattern):
                if existing.name not in keep:
                    existing.unlink(missing_ok=True)
    return manifest


def build(printings, directory, image_dir=None, fetch=False, workers=8, limit=None, log=print, cancel=None):
    """
    Build or extend the pre-modern shield index in `directory` from local card images in `image_dir`
    and/or Scryfall URLs (when `fetch=True`, respecting Scryfall's 100 ms request gap and headers).
    printings: iterable of (printing_id, frame) or (printing_id, frame, image_uri).
    Existing patches are kept so repeated runs only process new printings.
    Returns (total_count, added_count, skipped_count).
    """
    import threading
    directory = Path(directory)
    image_dir = Path(image_dir) if image_dir else None
    existing = ShieldIndex.load(directory)
    have = {pid: existing.patches[i].copy() for i, pid in enumerate(existing.ids)} if existing else {}
    todo = []
    for entry in printings:
        pid, frame = entry[0], entry[1]
        uri = entry[2] if len(entry) > 2 else None
        if frame in SHIELD_BOX and pid not in have:
            todo.append((pid, frame, uri))
    if limit:
        todo = todo[:limit]
    log(f"Shield index: {len(have)} already stored, {len(todo)} to extract")
    if not todo or (image_dir is None and not fetch):
        return len(have), 0, len(todo)

    from card_scanner.core import image_index
    gate, next_start, stopped = threading.Lock(), [0.0], threading.Event()

    def _cancelled():
        return stopped.is_set() or (cancel is not None and cancel.is_set())

    def _fetch_bytes(uri):
        import requests
        with gate:
            now = time.monotonic()
            wait = next_start[0] - now
            if wait > 0:
                time.sleep(wait)
            next_start[0] = time.monotonic() + image_index.REQUEST_GAP
        if _cancelled():
            return None
        try:
            ans = requests.get(uri, headers=image_index.HEADERS, timeout=30)
            if ans.status_code in (403, 429):
                stopped.set()
                return None
            return ans.content if ans.ok else None
        except requests.RequestException:
            return None

    def _one(item):
        pid, frame, uri = item
        if _cancelled():
            return pid, None
        bgr = None
        if image_dir is not None:
            path = image_dir / f"{pid}.jpg"
            if path.is_file():
                bgr = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if bgr is None and fetch and uri:
            raw = _fetch_bytes(uri)
            if raw:
                bgr = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
        if bgr is None:
            return pid, None
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        return pid, extract_patch(rgb, frame)

    added = skipped = done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for pid, patch in pool.map(_one, todo):
            done += 1
            if patch is None:
                if not _cancelled():
                    skipped += 1
            else:
                have[pid] = patch
                added += 1
            if done % 2000 == 0 and added and not _cancelled():
                ids = sorted(have)
                write(directory, ids, [have[p] for p in ids])
                log(f"Shield index checkpoint: {done}/{len(todo)} (+{added}, {skipped} skipped)")
    if added or not existing:
        ids = sorted(have)
        write(directory, ids, [have[pid] for pid in ids])
    log(f"Shield index written: {len(have)} printings (+{added}, {skipped} skipped)")
    return len(have), added, skipped


def _cli():
    import argparse
    import sqlite3
    from card_scanner.config import Config

    parser = argparse.ArgumentParser(description="Build the pre-modern set-symbol shield index (32x24 uint8 patches)")
    parser.add_argument('--images', type=Path, default=None,
                        help="Optional folder of <Scryfall id>.jpg pictures to read before fetching from Scryfall")
    parser.add_argument('--no-fetch', action='store_true',
                        help="Do not download missing pictures from Scryfall (use --images only)")
    parser.add_argument('--limit', type=int, default=0, help="Stop after this many new printings")
    parser.add_argument('--out', type=Path, default=Config.DATA_DIR / 'image_index',
                        help="Output index folder (default: data/image_index)")
    parser.add_argument('--db', type=Path, default=Config.DATABASE_FILE,
                        help="Card database file (read-only)")
    parser.add_argument('--workers', type=int, default=8)
    args = parser.parse_args()

    conn = sqlite3.connect(f'file:{args.db}?mode=ro', uri=True)
    rows = conn.execute("SELECT id, frame, image_uri FROM cards WHERE frame IN ('1993', '1997', '2003') ORDER BY id").fetchall()
    conn.close()
    build(rows, args.out, image_dir=args.images, fetch=not args.no_fetch, workers=args.workers, limit=args.limit or None)


if __name__ == '__main__':
    _cli()
