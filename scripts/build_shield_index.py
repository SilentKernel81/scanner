#!/usr/bin/env python3
"""
Pre-modern shield index: 32 x 24 grayscale set-symbol patches (768 bytes each) for 1993 / 1997 / 2003
printings in data/image_index/ (~27 MB), used to break same-art ties on pre-modern cards that have no
bottom-left 3-letter set code:

    venv/bin/python scripts/build_shield_index.py                                           # fetch missing from Scryfall politely
    venv/bin/python scripts/build_shield_index.py --images ~/.cache/mtg-image-match/images  # use local cache first
    venv/bin/python scripts/build_shield_index.py --no-fetch --images FOLDER                # local cache only

Note: scripts/build_image_index.py and Settings > Card data > Update picture index also extract shield
patches automatically from the pictures they download. This script backfills an existing index.
The work is done by src/card_scanner/core/set_symbol.py; this file only starts its command line.
"""
import runpy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))

if __name__ == '__main__':
    runpy.run_module('card_scanner.core.set_symbol', run_name='__main__')
