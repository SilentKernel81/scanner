# printing_check.py
# Does the picture look like the printing the server resolved? A second opinion that does not go
# through the OCR or the AI - and, in SHADOW MODE (`observe`, which is log-only and changes nothing: it
# writes down where it disagrees), one that only watches. `live_read` is the part that acts: it is the first step of reading.mode 'evidence', the default.
#
# What it is for (docs/plans/IMAGE_MATCH_EXPERIMENT.md): the collector line does not always name the
# printing (a Secret Lair card prints the set and number of the card it is made from, so the server
# adds the base printing), and the vision AI misreads at least 12% of the cards it handles (a name and
# a number that agree with each other and with nothing in the picture).
#
# The rule: the capture and every printing in the image index are compared by their 96-byte fingerprints
# (image_index.py), in both orientations (a card upside down would otherwise match a wrong card with a
# clear lead: 2% of them did in the experiment). With R the printing the server resolved:
#       gap = similarity(best match) - similarity(R)
#   gap below AGREE_BELOW        'agree'     R looks like the picture as well as the best match does (a reprint with
#                                            the same art has almost the same fingerprint, so it agrees too)
#   gap from DISAGREE_FROM       'disagree'  the picture looks like something else: kind 'other_card' (the best match
#                                            is another card: a misread) or 'same_card' (another printing of the
#                                            same card: the printed line named the wrong printing)
#   between                      'weak'      written down, not counted as a disagreement
#   R not in the index           'not_indexed'  (a printing newer than the index)
# The two thresholds come from the experiment's data (scripts/experiments/image_match/calibrate_gap.py):
# among 10,677 pictures with labels not known to be wrong the gap was 0 for 95%, and 0.036 at the 99th
# percentile; the 20 labels known to be wrong all had a gap of 0.089 or more. At 0.06, 0.68% of the right
# labels would have been flagged (some of those are probably labels that were wrong too). 20 wrong cases
# is a small sample: that is what shadow mode is for. Measure on live scans before it changes anything.
#
# THE LOOKUP (since 2026-10-20, also shadow only) is the second half: what the picture and the strip ALONE would have
# answered, with no vision AI - to compare on live scans with what the AI answered before anything is switched off
# (the exit criteria are in docs/PROGRAM_DOCUMENTATION.md, "Printing check"). The rule is the experiment's rule A2:
# the printing the strip names (number AND set) if it is one of the picture's five nearest and looks as much like the
# picture as the best match; else the best match if it leads the second by IMAGE_LEAD; else it would send the card to
# review. By default it runs for the captures the AI read and for those nothing was read for ('ai_cases'): the cards the
# AI would no longer be needed for, ~3% of the captures; 'all' adds the OCR-confirmed ones at one more small OCR request each.
#
# Shadow mode writes one JSON line per card it looked at to data/logs/printing_check.jsonl, and a line in
# the log for each 'disagree'. `python scripts/printing_check_report.py` sums them up. The work is done by
# one background thread behind a small queue: a capture never waits for it, and nothing it does can fail one.

import json
import re
import logging
import queue
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from card_scanner.core import card_ocr, foil_marker, image_index, set_symbol, visual_embed
from card_scanner.core.database import names_match as database_names_match, search_key as database_search_key
# The decision itself is a pure function of plain data (core/reading/decide.py, docs/plans/READING_REFACTOR_PLAN.md); this module GATHERS the evidence
# for it. AGREE_BELOW and IMAGE_LEAD are defined there and kept here under the names this module always exported.
from card_scanner.core.reading import capture as reading_capture, record as reading_record
from card_scanner.core.reading.decide import (AGREE_BELOW, IMAGE_LEAD, TIE_MIN_SIMILARITY, TIE_WINDOW, _premodern_printed_number,
                                              accept_printing, confirm_by_ocr, decide_finish, decide_premodern_tie,
                                              decide_printing, plain_number, premodern_tie_pool)

logger = logging.getLogger('ai')

DISAGREE_FROM = 0.06
# Cascade -> Fusion weight when a v2 embedding sidecar is loaded and phash_rgb_v1 alone is unsure:
# fused_sim = FUSION_HASH_WEIGHT * phash_sim + (1 - FUSION_HASH_WEIGHT) * embed_sim
FUSION_HASH_WEIGHT = 0.5


def is_back_face_read(read_name, card):
    """
    Whether `read_name` matches a NON-FRONT face of a double-faced card ('Front // Back') and not its front face.
    Used to avoid falsely rejecting back-face scans (such as Marvel Classic Comic covers on the back of DFCs)
    against a front-face-only image index before back faces have been indexed.
    """
    if not read_name or not card:
        return False
    full_name = card.get('name') or ''
    if ' // ' not in full_name:
        return False
    faces = [face.strip() for face in full_name.split(' // ') if face.strip()]
    if len(faces) < 2:
        return False
    flavor_faces = [face.strip() for face in (card.get('flavor_name') or '').split(' // ')] if card.get('flavor_name') else []
    front_flavor = flavor_faces[0] if flavor_faces else None
    if database_names_match(read_name, {'name': faces[0], 'flavor_name': front_flavor}):
        return False
    for index, face in enumerate(faces[1:], start=1):
        flavor = flavor_faces[index] if index < len(flavor_faces) else None
        if database_names_match(read_name, {'name': face, 'flavor_name': flavor}):
            return True
    return False


def name_only_partly_read(read_name, card):
    """
    Whether the name the OCR read is only a FRAGMENT of the name of the card it was resolved to - the sign that the name did not confirm the card
    and the printed set + number did all the work. Deadpool's Secret Lair `Lightning Bolt` has a sticker over the title, the OCR reads "Lightning",
    and its printed line "GN2 042" is the Game Night card `Lightning Strike`: the lookup takes a prefix as a name (names_match accepts one, for a
    legendary name shortened to its first word) and confirms the wrong card. Measured on the 6,374 OCR-confirmed pictures of the evaluation set
    (scripts/experiments/image_match/measure_contradiction_live.py): 18 reads were a fragment, 15 of them a card the picture agrees with and the
    other 3 exactly those Lightning Strikes.
    Not a fragment: the whole name, a whole face of a double-faced card ("A // B"), the flavor name (a Secret Lair is printed under it), a legendary name
    cut at its comma ("Thanos" of "Thanos, the Mad Titan"), or noise that is more than a fragment (a stray glyph, a mana symbol): those are whole or
    different names, and a different name is not this rule's business (the name check of the lookup has them).
    """
    def key(text):
        return ''.join(ch for ch in database_search_key(text) or '' if ch.isalnum())

    read = key(read_name)
    if not read:
        return False
    names = []
    for full in (card.get('name'), card.get('flavor_name')):
        for face in (full or '').split('//'):
            names.append(face)
    explained, fragment = False, False
    for face in names:
        whole = key(face)
        if not whole:
            continue
        if read == whole or read == key(face.split(',')[0]):
            explained = True                                 # the whole name, or a legendary name cut at the comma
        elif whole.startswith(read) or whole.endswith(read):
            fragment = True                                  # a piece of it, from either end
    return fragment and not explained
# Guards for a decision made by the picture ALONE (live_read, reading.mode 'evidence'). The lead over the second printing is relative: with an index that
# lacks the card's printing (newer than the index, or a stale index) an unrelated best match can still lead. Measured with
# scripts/experiments/image_match/calibrate_uncovered.py on 428 real pictures, each also with its own printing removed from the index (every add is then wrong):
# the lead alone still added 36%; the strip rule below brought that to 5.4% at no cost to covered cards; adding this floor, 4.0% at -1.1 points of covered
# cards (they go to the AI). A higher floor costs more than it helps: a covered camera picture is only 0.66 similar to Scryfall's scan (median), and the
# same-art reprints of an uncovered one stay in the index and score high.
IMAGE_MIN_SIMILARITY = 0.5
# A 'strong' decision (the strip names a printing the picture agrees with) needs a floor of its own, far lower: a Codex review of 2026-10-20 showed that without one a collector line
# naming ANY of the five nearest printings was enough, even when every candidate looked unlike the capture (a probe gave 'strong' at a similarity of 0.10) - a degraded capture with a
# misread collector line would then bypass the AI and be added. Measured (scripts/experiments/image_match/calibrate_strong.py, 1,517 'strong' decisions on real pictures, none wrong):
# the printings they pick have a similarity of at least 0.245 (1st percentile 0.355, median 0.68); 0.30 refuses 5 of them (0.33%, they go to the AI) and everything near the 0.10 of
# the probe. A backstop calibrated against the correct ones - no wrong 'strong' decision exists in the data to calibrate against.
STRONG_MIN_SIMILARITY = 0.30
# Which way up a card is, as the picture search says (it compares a picture in both orientations and the better one counts), is believed only when the better orientation is similar enough
# to a printing AND clearly better than the other one. Measured on 1,628 evaluation pictures (scripts/experiments/image_match/orientation_margin.py): the better orientation matches at a
# median of 0.68 (5th percentile 0.43) and beats the other by a median of 0.44 (5th percentile 0.18, 1st 0.06); these two floors leave 6.2% of the pictures 'unknown'. What it is for: the foil
# network cut at a fixed place of the card (foil_marker.FIXED_BOX) must not be fed an upside-down card (a Codex review of 2026-10-20: 5 of 30 turned pictures got a confident wrong finish) -
# 'unknown' costs only the AI's check, a wrong orientation costs a silent wrong finish, so the margin is the conservative one.
ORIENTATION_MIN_SIMILARITY = 0.30
ORIENTATION_MIN_MARGIN = 0.20
FLAT_CARD_MIN_SIMILARITY = 0.30      # PrintingCheck.flat_card: a rectangle that looks less like any printing than this is not taken for the card
# Which printings print the ★ / • marker the foil network reads (a Codex review of 2026-10-20: knowing which way up a card is does not say it has a marker, and the network has only the two outputs
# foil / non-foil - on an older frame it would classify whatever sits in the box, with a confident answer). The evaluation set the network was trained and measured on holds only releases of 2023,
# 2025 and 2026, all in the modern frame; the earliest set where the OCR reads a marker is The Lord of the Rings (2023-06-23, on 83% of its cards, nothing older is in the data to say
# otherwise). So a printing counts as marker-bearing from that date on, in the '2015' frame only (a retro frame in a new set prints the old collector line). Conservative on purpose: a card that
# prints a marker but is older, or whose frame is another, is left to the AI's check - never guessed.
MARKER_FROM = '2023-06-23'
MARKER_FRAME = '2015'
# More printings than this that the picture cannot tell apart from its best match (a blank or featureless picture ties thousands) is too ambiguous to say the card prints a marker, and each one is a
# database read: past it the answer is 'no' without looking. Same-art reprints are a handful to a few dozen (basic lands the most).
MARKER_MAX_TIED = 200
# Pre-modern tie-breaking: maximum printings within TIE_WINDOW of the best match to compare (beyond this is too ambiguous)
TIE_MAX_CANDIDATES = 25
# What a card read by live_read is said to be read by (route_identified's `reader`, the scanned-cards log): the picture ALONE (its printing is the best match, clear of the next; nothing else decided it)
# or the picture WITH the collector line (the strip named a printing the picture agrees with: 'strong'). Two names so the log says which: how much OCR contributes is the question the metrics are for.
PICTURE_READER = 'picture'
EVIDENCE_READER = 'picture+strip'
PICTURE_READERS = (PICTURE_READER, EVIDENCE_READER)
LOOKUP_MODES = ('ai_cases', 'all', 'off')
QUEUE_SIZE = 200                  # captures waiting to be looked at: more are dropped (it is only a second opinion)
LOG_LIMIT = 10 * 1024 * 1024      # the log is renamed to .1 beyond this (the old .1 goes)

# What PrintingCheck._strip_printing answers besides a card or None (no such printing): the strip read no whole line; the card database could not say
NO_LINE, LOOKUP_FAILED = object(), object()


def read_strip(ocr, card_rgb):
    """
    (number, set_code) the OCR reader (card_ocr.CardOcr) reads from the bottom-left strip of a flat card - the collector line and the
    set line, enlarged when the card image is small (foil_marker.strip_of): ('', '') when it read neither. One more small request.
    """
    lines = ocr.read_lines(foil_marker.strip_of(card_rgb))
    return card_ocr.parse_strip(lines) if lines else ('', '')


def ocr_agrees(read, card, printing_at, lead=None, strip=None):
    """
    Whether a full-card OCR read (card_ocr.parse_magic: name, collector_number, set_code) CONFIRMS the printing the picture alone chose (a card dict: name, flavor_name, set_code,
    number). Its name must be the card's (database.names_match - a face, the flavor name, a misread forgiven). And when it read a whole collector line (a set AND a number) that is
    not the chosen printing's, `printing_at(set, number)` (database.get_card_by_set_number) says what that line names:
      - another printing of the SAME card - the OCR read printing B where the picture chose A (a fifth Codex review of 2026-10-20): not confirmed;
      - nothing in the card data - perhaps a card newer than it: not confirmed;
      - a DIFFERENT card - a Secret Lair prints another card's line by design (Deadpool's Lightning Bolt reads `GN2 042`, Lightning Strike), or the OCR misread the number
        (`SPM 069` is Swarm, the card is Shocker #89): that line is no evidence about this card's printing, and the name decides. Rejecting these too refused 28 of 49 correct
        picture decisions and prevented no error (confirm_cost.py).
    A part of the line (only a set, only a number) names no printing and is not used. The server (Identification._ocr_names) and the measurement
    (scripts/experiments/image_match/confirm_cost.py) both ask this one. Since step 5 of docs/plans/READING_REVIEW_2026-10-21_PLAN.md it is two halves: ocr_facts gathers (the
    names_match, the lookup, the oracle-id comparison) and the pure core/reading/decide.confirm_by_ocr decides - so the Android app passes the same case file.
    """
    # lead: the picture's lead over the second printing - from decide.LEAD_WAIVES_NAME on, the name is not needed (decide.confirm_by_ocr)
    # strip: the strip's read ({'set', 'number'}), the second line a name naming another card is checked against (ocr_facts)
    return confirm_by_ocr(ocr_facts(read, card, printing_at, strip), lead)['accepted']


def printing_named_by_line(lookup, set_code, number):
    """
    The printing a whole collector line names, or None: lookup is database.get_card_by_set_number(set, number, exact=False). A number with a LETTER SUFFIX
    ("233a", "0245p") is looked up AS WRITTEN only - leading zeros off ("0233a" -> "233a"), then as read - and when the card data has no such printing the
    answer is None (unknown: a printing the card data lacks - the picture alone is then refused, strip_names_unknown / line_names unknown). Never by its
    digits: two Codex reviews of 2026-10-21 - the digits alone (database.collector_number_variants) take "233a" for "233" (ZEN has both Plains), which
    hid a line naming another printing; and falling back to the digits when the suffixed printing is MISSING from the card data (card data older than
    the card) made the line "confirm" the base printing the picture chose. An OCR-misread suffix therefore costs a review, never a wrong printing (unknown
    strips were 13 of 47 picture-alone decisions on the server, all right: time, not errors). A number of digits alone is looked up as always.
    """
    number = (number or '').strip()
    if re.search(r'\d', number) and re.search(r'[^\d]', number):
        plain = re.sub(r'^0+(?=\d)', '', number)
        for written in dict.fromkeys((plain, number)):        # each once, in that order
            found = lookup(set_code, written, exact=True)
            if found:
                return found
        return None                                            # fail closed: the suffixed printing is not in the card data
    return lookup(set_code, number)


def _line_names(set_code, number, card, printing_at):
    """
    What a whole collector line (a set AND a number) names, next to the printing the picture chose: (None | 'chosen' | 'other_card' | 'same_card' | 'unknown' |
    'lookup_failed', the printing it names or None) - see decide.confirm_by_ocr for the values. A part of a line (only a set, only a number) names nothing: (None, None).
    """
    number, set_code = (number or '').strip(), (set_code or '').strip().lower()
    if not (number and set_code):
        return None, None                                                  # no whole line
    if set_code == (card.get('set_code') or '').lower() and plain_number(number).lower() == plain_number(card.get('number')).lower():
        return 'chosen', None                                              # the very printing the picture chose
    try:
        named = printing_at(set_code, number)
    except Exception as e:
        logger.debug(f"Printing check: a collector line could not be looked up: {e}")
        return 'lookup_failed', None                                       # cannot say what it names: not confirmed
    if not named:
        return 'unknown', None                                             # a printing the card data does not have
    # The same card: the same oracle id - or, when either lacks one, the same name exactly (never names_match's forgiveness, which is for OCR misreads: it takes
    # Lightning Strike for Lightning Bolt, and the Secret Lair's printed line would then count as another printing of the Bolt)
    if named.get('oracle_id') and card.get('oracle_id'):
        same_card = named['oracle_id'] == card['oracle_id']
    else:
        same_card = (database_search_key(named.get('name')) or '') == (database_search_key(card.get('name')) or '-')
    return ('same_card' if same_card else 'other_card'), named


def ocr_facts(read, card, printing_at, strip=None):
    """
    What a full-card OCR read says about the printing the picture alone chose, as decide.confirm_by_ocr takes it: {'name_matches', 'line_names', 'name_of_other_line',
    'strip_names'} (see there). Every lookup is here. A read of nothing is {'name_matches': False, 'line_names': None, 'name_of_other_line': False} and what the strip's
    line names (strip_names: the same values as line_names, None without a strip or a whole line in it). The line is looked up
    WHATEVER the name says: since a clear lead can stand in for the name (decide.LEAD_WAIVES_NAME, 2026-10-21) the line is then the only check left on the printing - a
    misread name must not hide a line naming another printing.
    strip: the strip's own read ({'set', 'number'}, live_read's reading['strip']; None: not given) - the second collector line name_of_other_line is checked against.
    name_of_other_line: the name the OCR read is not the chosen card's but IS the card a whole collector line names - the OCR's own line, or the strip's. Two readings
    then point at the same OTHER card, which is a contradiction, not a misread (a Codex review of 2026-10-21: the lead waiver let a picture overrule exactly that). A
    Secret Lair that prints another card's name shows it with a part of a line at most (the Deadpool Sol Ring: 'Worn', 'SCD' and no number), so this costs the
    waiver nothing measured (confirm_cost.py --with-lead).
    """
    if not card:
        return {'name_matches': False, 'line_names': None, 'name_of_other_line': False, 'strip_names': None}
    # The strip's whole line, looked up whatever the OCR read - also when it read nothing: a strip naming another printing of the SAME card refuses the picture alone
    # whatever its lead and whatever name was read (decide.confirm_by_ocr; a Codex review of 2026-10-21 - the lead says which card, never which printing)
    strip_names, strip_named = _line_names(strip.get('set'), strip.get('number'), card, printing_at) if strip else (None, None)
    if not read:
        return {'name_matches': False, 'line_names': None, 'name_of_other_line': False, 'strip_names': strip_names}
    name = read.get('name')
    name_matches = bool(name) and database_names_match(name, {'name': card.get('name'), 'flavor_name': card.get('flavor_name')})
    line_names, named = _line_names(read.get('set_code'), read.get('collector_number'), card, printing_at)
    name_of_other_line = False
    if name and not name_matches:
        # the other cards a whole line names: the OCR's and the strip's
        others = [o for names, o in ((line_names, named), (strip_names, strip_named)) if names == 'other_card']
        name_of_other_line = any(database_names_match(name, {'name': o.get('name'), 'flavor_name': o.get('flavor_name')}) for o in others)
    # another printing of this card: not confirmed; another card's line: no evidence about this card's printing, the name (or the lead) decides - unless the name
    # read IS that other card's
    return {'name_matches': name_matches, 'line_names': line_names, 'name_of_other_line': name_of_other_line, 'strip_names': strip_names}


def prints_a_marker(card):
    """
    Whether a printing (card dict: released_at, frame) is one the foil network AT ITS FIXED PLACE was measured on: released from MARKER_FROM on, in the MARKER_FRAME frame. False
    for anything missing or unreadable. For the set line the OCR FOUND, the wider marker_on_line holds.
    """
    return bool(card) and (card.get('released_at') or '') >= MARKER_FROM and card.get('frame') == MARKER_FRAME


def marker_on_line(card):
    """
    Whether the ★ / • on a printing's set line says its finish, where the OCR FOUND that line (the strip's symbol, and the network cut at the OCR's own box): every printing
    in the MARKER_FRAME frame, whatever its date - since 2026-11-25. Measured on the owner's full-size captures of 2014 - 2023 printings in that frame (KTK, ORI, SOI, EMN, KLD,
    M19, GRN, M20, IKO, DMR, The List): 4 foils with a ★ (the network sure of a foil on 3, the 4th's set line not found), 20 regular copies with a • (the network agreeing
    on 17, unsure on 3) - few foils, so watch the reading log. Older
    frames (1993 / 1997 / 2003) print no marker at all: only the printing's own finishes count there. The fixed-place crop (OCR off) keeps the narrower prints_a_marker.
    """
    return bool(card) and card.get('frame') == MARKER_FRAME


def orientation_established(search):
    """
    Whether a search (PrintingCheck._search) says which way up the card is with confidence: the better orientation looks like a printing (ORIENTATION_MIN_SIMILARITY) and is clearly ahead
    of the other one (ORIENTATION_MIN_MARGIN). Nothing else says so: a decision about a PRINTING compares the nearest printings within the winning orientation, not the two orientations -
    a picture can pass 0.5 similarity and a lead of 0.05 and still be as near to the other orientation (a Codex review of 2026-10-20). The one test for everything that reads a place that
    is only where it should be on an upright card (PrintingCheck.upright, live_read's fixed foil crop).
    """
    as_given, turned = search['nearest']
    best, other = (turned, as_given) if search['rotated'] else (as_given, turned)
    similarity = float(image_index.similarity(best))
    margin = similarity - float(image_index.similarity(other))
    return similarity >= ORIENTATION_MIN_SIMILARITY and margin >= ORIENTATION_MIN_MARGIN


def saw_a_set_line(strip):
    """Whether a strip's read found the set line (a set code, a marker, or the network asked about one): a number alone can be anything on the wrong end of a card"""
    return bool(strip.get('set')) or strip.get('symbol', 'unknown') != 'unknown' or strip.get('net') is not None


def read_strip_evidence(ocr, card_rgb, net=None):
    """
    The strip's evidence in full (phase 2b): {'number', 'set', 'symbol', 'net'} from ONE read of the bottom-left strip. symbol: the foil symbol the OCR read in the
    set line ('foil', 'non-foil', 'unknown'); net: the foil network's probability of a foil - asked whenever there is a network (a foil_marker.FoilMarker; a separate
    instance from the live path's) and a set line, also beside a symbol the OCR read (since 2026-11-25: a sure network against the symbol makes the finish unknown,
    decide_finish - the OCR reads a foil's ★ as a dot now and then) - else None. A network that fails beside a symbol the OCR read leaves net None (the symbol
    stands, as it did before the network was asked there); without a symbol its failure is raised, as always. Uses foil_marker's helpers, and leaves
    foil_marker.read (the live path) alone.
    """
    if ocr is None:
        # OCR switched off: no number, no set, no symbol - but the foil network can still be asked about the set line at its fixed place (foil_marker.FIXED_BOX)
        crop = foil_marker.fixed_crop(card_rgb) if net is not None else None
        return {'number': '', 'set': '', 'symbol': 'unknown', 'net': net.probability(crop) if crop is not None else None}
    strip = foil_marker.strip_of(card_rgb)
    lines = ocr.read_lines(strip)
    if not lines:
        return {'number': '', 'set': '', 'symbol': 'unknown', 'net': None}
    number, set_code = card_ocr.parse_strip(lines)
    line = foil_marker.set_line(lines)
    symbol = foil_marker.symbol_read(line) if line else 'unknown'
    probability = None
    if net is not None and line is not None:
        crop = foil_marker.set_line_crop(strip, line['box'])
        if crop is not None:
            try:
                probability = net.probability(crop)
            except Exception:
                if symbol == 'unknown':
                    raise
    return {'number': number, 'set': set_code, 'symbol': symbol, 'net': probability}


class StripReader:
    """
    The lookup's strip reader: a light-ocr reader OF ITS OWN, never the live one. A second light-ocr process, started on the first strip it is
    asked for and stopped when it has been idle for `idle_stop` seconds (the lookup is for ~3% of the captures: the models need not stay in
    memory), one request at a time. Why not the live reader (a review of 2026-10-20): `CardOcr.read_lines` holds that reader's request lock
    while it waits, so a slow shadow request would hold up the live OCR worker for up to its 10 s time-out, and a time-out stops the shared
    process and starts its 60 s cool-down - after which the live captures go to the AI. Shadow mode must not be able to do that: here a stalled or
    failed read can only spoil this reader.
    Called with a flat card (RGB) it returns (number, set_code), ('', '') for what was not read or while OCR is off (ocr_enabled(): the person's
    choice, and it would start a reader); an exception from the reader goes to the caller (PrintingCheck, which goes on by the picture alone).
    `read` gives the strip's evidence in full (read_strip_evidence: also the foil symbol and, with `foil_net`, the network's probability) from the same one read.
    """

    IDLE_STOP = 120

    def __init__(self, ocr_enabled=lambda: True, make_reader=None, idle_stop=IDLE_STOP, foil_net=None):
        self.ocr_enabled = ocr_enabled
        self._make = make_reader or card_ocr.CardOcr
        self._idle_stop = idle_stop
        self._net = foil_net                          # a foil_marker.FoilMarker of its own (not the live path's), or None
        self._reader = None
        self._last_used = 0.0
        self._timer = None
        self._closed = False
        self._lock = threading.Lock()                 # one request at a time; also guards starting and stopping

    def read(self, rgb):
        """The strip's evidence in full ({'number', 'set', 'symbol', 'net'}; read_strip_evidence), or nothing while OCR is off"""
        if not self.ocr_enabled():
            return {'number': '', 'set': '', 'symbol': 'unknown', 'net': None}
        with self._lock:
            if self._closed:
                return {'number': '', 'set': '', 'symbol': 'unknown', 'net': None}
            if self._reader is None:
                self._reader = self._make()
            self._last_used = time.monotonic()
            self._arm()
            return read_strip_evidence(self._reader, rgb, self._net)

    def __call__(self, rgb):
        evidence = self.read(rgb)
        return evidence['number'], evidence['set']

    def _arm(self):
        """(Re)start the idle timer: the reader stops idle_stop seconds after the last strip"""
        if self._timer is not None:
            self._timer.cancel()
        self._timer = threading.Timer(self._idle_stop, self._idle)
        self._timer.daemon = True
        self._timer.start()

    def _idle(self):
        with self._lock:                              # waits for a request in progress
            if time.monotonic() - self._last_used >= self._idle_stop:    # not used again since this timer was set
                self._stop()

    def _stop(self):
        if self._reader is not None:
            try:
                self._reader.stop()
            except Exception:
                pass
            self._reader = None

    def close(self):
        """Stops the reader now (the server's shutdown)"""
        with self._lock:
            self._closed = True
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._stop()


_plain_number = plain_number      # the name this module had for it; the function now lives in core/reading/decide.py


def verdict_for(gap):
    """'agree' / 'weak' / 'disagree' for a gap (best match's similarity minus the resolved printing's)"""
    if gap < AGREE_BELOW:
        return 'agree'
    return 'disagree' if gap >= DISAGREE_FROM else 'weak'


class PrintingCheck:
    """
    Looks at the cards the server resolved (the check) and at what the picture and the strip alone would have answered (the lookup).
    mode: 'shadow' (log only) or 'off'.
    lookup: which captures also get the lookup - 'ai_cases' (those the vision AI read, or nothing read: the cards the AI would no longer
    be needed for), 'all' (every capture: the OCR-confirmed ones show how often the picture agrees on easy cards, at the price of one
    more small OCR request for each) or 'off'.
    strip_reader: a function (RGB flat card) -> (number, set_code) for the lookup (read_strip with the server's OCR reader), or None:
    the lookup then goes by the picture alone.
    """

    def __init__(self, database, index_folder, log_file, mode='shadow', lookup='ai_cases', strip_reader=None, finish_for=None, game_id=None, embedder=None):
        self.database = database
        # game_id(): the game whose card data the index is measured against (missing_printings) - the server passes games.active_id; a script that makes one without
        # it gets Magic, the one game an index exists for
        self.game_id = game_id or (lambda: 'mtg')
        self.index_folder = Path(index_folder)
        self.log_file = Path(log_file)
        self.mode = mode if mode in ('shadow', 'off') else 'shadow'
        self.lookup_mode = lookup if lookup in LOOKUP_MODES else 'ai_cases'
        self.strip_reader = strip_reader
        # finish_for(card, foil): the finish the SERVER chose for a card it added ('regular', 'foil', 'surge'; Game.suggested_finish), given the marker
        # it read; the server hands it in so that core/ needs no game code. None: the finish evidence is logged without a comparison.
        self.finish_for = finish_for
        self._index = None
        self._index_stamp = 'not looked at yet'   # meta.json's modification time when the index was loaded (None: no index)
        self._shields = None
        self._shields_stamp = 'not looked at yet'
        self._shields_lock = threading.Lock()
        self._embedder = embedder
        self._embedder_checked = embedder is not None
        self._embedder_lock = threading.Lock()
        self._queue = queue.Queue(QUEUE_SIZE)
        self._thread = None
        self._lock = threading.Lock()       # starting the thread, loading the index
        self._said_no_index = False
        self._failures = 0
        self._coverage_lock = threading.Lock()
        self._coverage = (None, None)       # (the index's stamp and the card data's download time it was counted for, how many printings the index lacks)

    # ------------------------------------------------------------------ the index

    def missing_printings(self):
        """
        How many printings of the card data the index LACKS - every one, with a picture address or without (a printing with no picture can never be indexed, so it can never be
        the picture's match either: a card of it would be added as another printing; a second Codex review of 2026-10-20; there were none in the card data then): 0 when it covers the card data, None when that cannot be said (no index, or the card data could not
        be read). A card the picture alone decides may be added only at 0 (a Codex review of 2026-10-20: a printing the index lacks cannot be the picture's best match, so with no
        strip to say otherwise another printing would be added in its place - 4% of the simulated missing printings). Counted once per index generation and card data download
        (a pass over every printing, a few tenths of a second), then remembered: the next card update or index build counts again.
        """
        index = self.index()
        if index is None:
            return None
        try:
            stamp = (self._index_stamp, (self.database.get_data_info(self.game_id()) or {}).get('downloaded_at'))
        except Exception as e:
            logger.debug(f"Printing check: the card data's date could not be read: {e}")
            return None
        with self._coverage_lock:
            if self._coverage[0] != stamp:
                try:
                    missing = sum(1 for printing, _address in self.database.printing_images() if index.row(printing) is None)
                    back_fn = getattr(self.database, 'printing_back_images', None)
                    if callable(back_fn):
                        has_back = getattr(index, 'has_back', None)
                        missing += sum(
                            1 for printing, address in back_fn()
                            if address and index.row(printing) is not None and not (callable(has_back) and has_back(printing))
                        )
                except Exception as e:
                    logger.debug(f"Printing check: the index's coverage could not be counted: {e}")
                    return None                                             # not remembered: asked again on the next card
                self._coverage = (stamp, missing)
            return self._coverage[1]

    def index(self):
        """The image index, loaded when first needed and again when it was rebuilt; None when there is none (said once in the log)"""
        meta = self.index_folder / image_index.MANIFEST      # replaced whenever a new generation is published
        try:
            stamp = meta.stat().st_mtime_ns
        except OSError:
            stamp = None
        with self._lock:
            if stamp != self._index_stamp:     # first call, or the index was rebuilt (an unusable one is not tried again until it changes)
                self._index = image_index.ImageIndex.load(self.index_folder) if stamp is not None else None
                self._index_stamp = stamp
                if self._index is not None:
                    back_note = f", {len(self._index.back_ids)} back faces" if getattr(self._index, 'back_ids', None) else ""
                    sidecar_note = ", + v2 sidecar" if getattr(self._index, 'has_embeddings', False) else ""
                    logger.info(f"Printing check: image index loaded ({len(self._index)} printings{back_note}, built {self._index.built}{sidecar_note})")
            if self._index is None and not self._said_no_index:
                self._said_no_index = True
                logger.info("Printing check: no image index (build one with scripts/build_image_index.py): nothing is checked")
            return self._index

    def shields(self):
        """Pre-modern shield patch store (set_symbol.ShieldIndex), loaded lazily on first pre-modern tie and reloaded if rebuilt; None if absent."""
        meta = self.index_folder / set_symbol.MANIFEST
        try:
            stamp = meta.stat().st_mtime_ns
        except OSError:
            stamp = None
        with self._shields_lock:
            if stamp != self._shields_stamp:
                self._shields = set_symbol.ShieldIndex.load(self.index_folder) if stamp is not None else None
                self._shields_stamp = stamp
                if self._shields is not None:
                    logger.info(f"Printing check: shield index loaded ({len(self._shields)} pre-modern printings, built {self._shields.built})")
            return self._shields

    # ------------------------------------------------------------------ the check

    def _search(self, rgb):
        """
        The capture against every printing, in both orientations (the better one counts): the index, the distance to every row, whether the
        card was upside down, and the five nearest rows with their similarities (nearest first). None without an index.
        Done ONCE per capture while the reading has a current capture (core/reading/capture.py): live_read, contradicts / disagrees, upright and
        verdict_of all ask about the same flat card, and the second ask is the first's answer. Without one (the shadow worker, the review screen) it is
        computed every time, as before.
        """
        return reading_capture.get('search', rgb, lambda: self._search_now(rgb))

    def _search_now(self, rgb):
        """_search, computed (see there)"""
        index = self.index()
        if index is None or not len(index):
            return None
        upright_hash = reading_capture.get('hash_upright', rgb, lambda: image_index.hash_card(rgb))
        upright = index.distances(upright_hash)
        if self._known_upright():
            # The person says this camera's cards all lie the same way (Settings > Cameras): nothing to guess. 'nearest' then shows the other way as no match at all
            top, sims = self._nearest_rows(upright)
            return {'index': index, 'distances': upright, 'rotated': False, 'top': top, 'sims': sims, 'nearest': (int(upright.min()), image_index.HASH_BITS),
                    'both': (upright, upright), 'known_upright': True}
        turned_hash = reading_capture.get('hash_turned', rgb, lambda: image_index.hash_card(cv2.rotate(rgb, cv2.ROTATE_180)))
        turned = index.distances(turned_hash)
        rotated = int(turned.min()) < int(upright.min())      # the card was put in upside down
        distances = turned if rotated else upright
        top, sims = self._nearest_rows(distances)
        return {'index': index, 'distances': distances, 'rotated': rotated, 'top': top, 'sims': sims,
                # the nearest row of each orientation (bits): how far the better orientation is ahead of the other (upright())
                'nearest': (int(upright.min()), int(turned.min())),
                'both': (upright, turned)}                    # live_read, when the strip shows the card lies the other way (_oriented)

    def _known_upright(self):
        """Whether the camera of the capture being read has its cards all the same way up (`cards_upright`, set by the server; no answer, or a failing one: not known)"""
        ask = getattr(self, 'cards_upright', None)
        try:
            return bool(ask()) if ask is not None else False
        except Exception:
            return False

    @staticmethod
    def _nearest_rows(distances):
        """The five nearest rows, nearest first, and their similarities"""
        k = min(5, len(distances))
        top = np.argpartition(distances, k - 1)[:k]
        top = top[np.argsort(distances[top], kind='stable')]
        return top, image_index.similarity(distances[top])

    @staticmethod
    def _top_from_sims(similarities):
        """The five highest-similarity rows, highest first, and their similarities"""
        k = min(5, len(similarities))
        top = np.argpartition(-similarities, k - 1)[:k]
        top = top[np.argsort(-similarities[top], kind='stable')]
        return top, similarities[top].astype(np.float64)

    def _get_embedder(self):
        """Lazy-load the v2 ONNX embedder only when an index with a v2 sidecar actually needs it."""
        if not self._embedder_checked:
            with self._embedder_lock:
                if not self._embedder_checked:
                    self._embedder = visual_embed.load()
                    self._embedder_checked = True
        return self._embedder

    def _search_fused(self, rgb, search):
        """
        v2 Cascade -> Fusion search: combines the already-computed phash_rgb_v1 similarities with cosine similarities
        from the v2 int8 sidecar (FUSION_HASH_WEIGHT * phash + (1 - FUSION_HASH_WEIGHT) * embed). Called ONLY when
        phash_rgb_v1 alone returned 'review' or failed a similarity floor (~2% of cards). Returns None if unavailable.
        """
        index = search['index']
        if not getattr(index, 'has_embeddings', False) or 'both' not in search:
            return None
        embedder = self._get_embedder()
        if embedder is None:
            return None

        def compute():
            w_hash = FUSION_HASH_WEIGHT
            w_emb = 1.0 - w_hash
            emb_up = embedder.embed(rgb)
            sim_up = (w_hash * image_index.similarity(search['both'][0]) + w_emb * index.embed_similarities(emb_up)).astype(np.float32)
            if search.get('known_upright'):
                top, sims = self._top_from_sims(sim_up)
                return {'index': index, 'similarities': sim_up, 'rotated': False, 'top': top, 'sims': sims,
                        'both_sims': (sim_up, sim_up), 'known_upright': True, 'fused': True}
            emb_turn = embedder.embed(cv2.rotate(rgb, cv2.ROTATE_180))
            sim_turn = (w_hash * image_index.similarity(search['both'][1]) + w_emb * index.embed_similarities(emb_turn)).astype(np.float32)
            rotated = float(sim_turn.max()) > float(sim_up.max())
            chosen = sim_turn if rotated else sim_up
            top, sims = self._top_from_sims(chosen)
            return {'index': index, 'similarities': chosen, 'rotated': rotated, 'top': top, 'sims': sims,
                    'both_sims': (sim_up, sim_turn), 'fused': True}

        return reading_capture.get('search_fused', rgb, compute)

    def _oriented_fused(self, fused, rotated):
        """The fused search as seen with the card lying this way (same role as _oriented for phash searches)."""
        if bool(rotated) == bool(fused['rotated']) or 'both_sims' not in fused:
            return fused
        similarities = fused['both_sims'][int(bool(rotated))]
        top, sims = self._top_from_sims(similarities)
        return {**fused, 'similarities': similarities, 'rotated': bool(rotated), 'top': top, 'sims': sims}

    def _oriented(self, search, rotated):
        """The search as seen with the card lying this way: its candidates must be those of the orientation the strip was actually read in"""
        if bool(rotated) == bool(search['rotated']) or 'both' not in search:
            return search
        distances = search['both'][int(bool(rotated))]
        top, sims = self._nearest_rows(distances)
        return {**search, 'distances': distances, 'rotated': bool(rotated), 'top': top, 'sims': sims}

    def flat_card(self, image):
        """
        The card inside a picture that is more than the card (a fixed capture area with no outline found): the rectangle of image_index.card_regions that looks most
        like a printing - or None, and the picture is used as it is, when none is clearly a card (FLAT_CARD_MIN_SIMILARITY) or none beats the whole picture, or there
        is no index. Measured 2026-11-23 on 34 captures of a fixed area over a stacked pile: the right printing first in 3 of them as drawn, in 34 of 34 cut this way.
        Never raises: this is never a reason to lose a card.
        """
        try:
            index = self.index()
            if index is None or not len(index):
                return None

            known_upright = self._known_upright()

            def nearest(picture):
                best_distance = int(index.distances(image_index.hash_card(picture)).min())
                if known_upright:
                    return best_distance
                turned = image_index.hash_card(cv2.rotate(picture, cv2.ROTATE_180))
                return min(best_distance, int(index.distances(turned).min()))
            best, chosen = nearest(image), None
            for x0, y0, x1, y1 in image_index.card_regions(image):
                candidate = image[y0:y1, x0:x1]
                distance = nearest(candidate)
                if distance < best:
                    best, chosen = distance, candidate
            if chosen is None or float(image_index.similarity(best)) < FLAT_CARD_MIN_SIMILARITY:
                return None
            return chosen.copy()
        except Exception as e:
            logger.warning(f"Printing check: the card could not be found inside the capture: {e}")
            return None

    def _cards_by_ids(self, printing_ids, method='cards_by_ids'):
        """{printing_id: card} in one database query when the database implements `method`, else one get_card_by_id at a time (test stand-ins)"""
        ids = list(dict.fromkeys(printing_ids))
        if not ids:
            return {}
        batch = getattr(type(self.database), method, None)
        if callable(batch) and not isinstance(self.database, type):
            found = batch(self.database, ids)
            if isinstance(found, dict):
                return found
        return {printing_id: card for printing_id in ids if (card := self.database.get_card_by_id(printing_id))}

    def marker_expected(self, search):
        """
        Whether the card the picture shows prints a foil marker, judged by EVERY printing of the index the picture cannot tell apart from its best match (less than AGREE_BELOW under it - the same ones
        decide_printing counts as agreeing, the best match included): ALL of them must be marker-bearing (prints_a_marker). Taken from the distances to the whole index, not from the five nearest rows
        of `top`: with five or more same-art reprints tied, an older one just outside those five would never be looked at (a Codex review of 2026-10-20). The printing itself is not known yet when the AI is
        about to identify the card. Measured on real pictures (the guard's first form, all five nearest, let only 15% of modern cards through): this rule lets 100% of 60 modern Scryfall scans and 100%
        of 374 of the owner's modern captures through and 0 of 60 old-frame scans, because a reprint in an older frame looks different enough to fall outside it. Fails closed: a printing the card
        data does not have, a read that fails, or more than MARKER_MAX_TIED printings tied, is False.
        """
        similarities = image_index.similarity(search['distances'])
        tied = np.flatnonzero(float(similarities.max()) - similarities < AGREE_BELOW)       # the best match is always among them
        if len(tied) > MARKER_MAX_TIED:
            return False
        try:
            ids = [search['index'].ids[int(row)] for row in tied]
            layouts = self._cards_by_ids(ids, method='marker_layouts_by_ids')
            return all(prints_a_marker(layouts.get(printing_id)) for printing_id in ids)
        except Exception as e:
            logger.debug(f"Printing check: the marker layout could not be judged: {e}")
            return False

    def upright(self, rgb, needs_marker=False):
        """
        The card (RGB) the right way up, as the picture search says - or None when that cannot be established: no index, or the better orientation does not look enough like any printing
        (ORIENTATION_MIN_SIMILARITY) or is not clearly better than the other (ORIENTATION_MIN_MARGIN). For what reads a place on the card that is only where it should be on an upright one
        (foil_marker.read_fixed); None must then mean 'unknown', never a guess. A card that is upright comes back as it is (the same array).
        needs_marker: also None unless the card prints a foil marker at all (marker_expected) - what the fixed foil crop needs, since the network answers foil / non-foil about whatever is in the box.
        """
        search = self._search(rgb)
        if search is None or not orientation_established(search) or (needs_marker and not self.marker_expected(search)):
            return None
        return cv2.rotate(rgb, cv2.ROTATE_180) if search['rotated'] else rgb

    def check(self, rgb, printing_id, search=None):
        """
        The verdict for a capture (RGB array) and the printing the server resolved for it: a dict, or None without an index.
        {'verdict', 'kind', 'gap', 'lead', 'rotated', 'best': {'id', 'similarity'}, 'resolved_similarity'}
        search: what _search gave for this picture, when the caller has it already.
        """
        search = search or self._search(rgb)
        if search is None:
            return None
        index, distances, top, sims = search['index'], search['distances'], search['top'], search['sims']
        result = {'rotated': search['rotated'], 'best': {'id': index.ids[int(top[0])], 'similarity': round(float(sims[0]), 4)},
                  'lead': round(float(sims[0] - sims[1]), 4) if len(top) > 1 else None}
        row = index.row(printing_id)
        if row is None:
            return {**result, 'verdict': 'not_indexed', 'kind': None, 'gap': None, 'resolved_similarity': None}
        resolved_similarity = float(image_index.similarity(distances[row]))
        gap = float(sims[0]) - resolved_similarity
        result.update(gap=round(gap, 4), resolved_similarity=round(resolved_similarity, 4), verdict=verdict_for(gap), kind=None)
        if result['verdict'] != 'agree':
            result['kind'] = self._kind(printing_id, index.ids[int(top[0])])
        return result

    def _strip_evidence(self, rgb, search):
        """
        The strip's evidence in full - {'number', 'set', 'symbol', 'net'} - from ONE read, of the card the right way up (a card the search found upside down is turned
        back first). A strip reader that has `read` (StripReader) gives it all; a plain function gives (number, set) and the foil evidence is 'unknown' / None.
        """
        upright = cv2.rotate(rgb, cv2.ROTATE_180) if search['rotated'] else rgb
        try:
            if self.strip_reader is None:
                return {'number': '', 'set': '', 'symbol': 'unknown', 'net': None}
            if hasattr(self.strip_reader, 'read'):
                return self.strip_reader.read(upright)
            number, set_code = self.strip_reader(upright)
            return {'number': number, 'set': set_code, 'symbol': 'unknown', 'net': None}
        except Exception as e:
            logger.debug(f"Printing check: the strip could not be read: {e}")
            return {'number': '', 'set': '', 'symbol': 'unknown', 'net': None}

    def lookup(self, rgb, resolved_id=None, search=None, strip=None):
        """
        What the picture and the strip ALONE would have answered, with no OCR of the whole card and no vision AI - the answer that would
        replace the AI's. The rule is the experiment's rule A2 (docs/plans/IMAGE_MATCH_EXPERIMENT.md, section 4):
          'strong'  the strip names a printing (number AND set) that is one of the picture's five nearest and looks as much like the
                    picture as the best match does (a reprint with the same art has almost the same fingerprint: the strip decides
                    among those) - that printing;
          'image'   else, the picture's best match when it leads the second by IMAGE_LEAD (0.05);
          'review'  else: it would not decide.
        The answer is compared with the printing the server resolved (resolved_id, from the OCR or the AI) when there is one:
        'against_resolved' is 'same_printing', 'same_card' (another printing of the card), 'other_card', 'picture_review' (it would not
        have decided) or, with no resolved printing, 'unresolved'. None without an index.
        {'path', 'printing': {'id', 'name', 'set', 'number', 'similarity'} or None, 'strip': {'number', 'set'}, 'lead', 'rotated', 'against_resolved'}
        """
        search = search or self._search(rgb)
        if search is None:
            return None
        index, top, sims = search['index'], search['top'], search['sims']
        # The strip is at the bottom left of the card the right way up: a card that was put in upside down (the search found its
        # fingerprint turned) is turned back first, or the strip cut would be the title area and the collector lines would be missed.
        # `strip`: the evidence the caller has read already (the shadow worker reads it once for the lookup and the finish)
        strip = strip or self._strip_evidence(rgb, search)
        number, set_code = strip['number'], strip['set']
        # The evidence as plain data (core/reading/evidence.py), every lookup done here - and then a pure function decides
        picture, cards = self._picture_evidence(search)
        decision = decide_printing(picture, {'number': number, 'set': set_code})
        printing = None
        if decision['printing_id'] is not None:
            card = cards[decision['printing_id']]
            printing = {'id': decision['printing_id'], 'name': card.get('name'), 'set': card.get('set_code'), 'number': card.get('number'),
                        'similarity': round(decision['similarity'], 4)}
        lead = decision['lead']
        return {'path': decision['path'], 'printing': printing, 'strip': {'number': number, 'set': set_code} if number or set_code else None,
                'lead': round(lead, 4) if lead is not None else None, 'rotated': search['rotated'],
                'against_resolved': self._against(resolved_id, printing)}

    def _picture_evidence(self, search):
        """
        What the picture says, as plain data (evidence.Picture), and the card dicts behind its candidates ({printing id: card}; {} for a
        printing the card database does not have). Every database read the decision needs is done here.
        """
        index = search['index']
        printing_ids = [index.ids[int(row)] for row in search['top']]
        fetched = self._cards_by_ids(printing_ids)
        cards, candidates = {}, []
        for printing_id, similarity in zip(printing_ids, search['sims']):
            card = cards[printing_id] = fetched.get(printing_id) or {}
            candidates.append({'id': printing_id, 'similarity': float(similarity), 'set': card.get('set_code'), 'number': card.get('number'),
                               'oracle_id': card.get('oracle_id'), 'finishes': card.get('finishes') or [],
                               'frame': card.get('frame'), 'border_color': card.get('border_color'), 'released_at': card.get('released_at')})
        return {'rotated': bool(search['rotated']), 'candidates': candidates}, cards

    def _tied_picture_evidence(self, search):
        """
        All indexed printings within TIE_WINDOW of the best match (nearest first, up to TIE_MAX_CANDIDATES),
        for pre-modern tie-breaking (a reprint like Llanowar Elves or a basic land can have > 5 tied printings).
        Returns (picture, cards) or (None, None) when too few or too many printings tie.
        """
        index = search['index']
        if 'similarities' in search:
            sims_all = search['similarities']
            best_sim = float(sims_all.max()) if len(sims_all) else -1.0
            if best_sim < TIE_MIN_SIMILARITY:
                return None, None
            rows = np.flatnonzero(sims_all >= best_sim - TIE_WINDOW)
            if len(rows) < 2 or len(rows) > TIE_MAX_CANDIDATES:
                return None, None
            order = rows[np.argsort(-sims_all[rows], kind='stable')]
            sims = sims_all[order].astype(np.float64)
        else:
            distances = search['distances']
            if not len(distances):
                return None, None
            best_dist = int(distances.min())
            best_sim = float(image_index.similarity(best_dist))
            if best_sim < TIE_MIN_SIMILARITY:
                return None, None
            max_dist = best_dist + int(np.floor(TIE_WINDOW * image_index.HASH_BITS / 2.0))
            rows = np.flatnonzero(distances <= max_dist)
            if len(rows) < 2 or len(rows) > TIE_MAX_CANDIDATES:
                return None, None
            order = rows[np.argsort(distances[rows], kind='stable')]
            sims = image_index.similarity(distances[order])
        printing_ids = [index.ids[int(row)] for row in order]
        fetched = self._cards_by_ids(printing_ids)
        cards, candidates = {}, []
        for printing_id, similarity in zip(printing_ids, sims):
            card = cards[printing_id] = fetched.get(printing_id) or {}
            candidates.append({'id': printing_id, 'similarity': float(similarity), 'set': card.get('set_code'), 'number': card.get('number'),
                               'oracle_id': card.get('oracle_id'), 'finishes': card.get('finishes') or [],
                               'frame': card.get('frame'), 'border_color': card.get('border_color'), 'released_at': card.get('released_at')})
        return {'rotated': bool(search['rotated']), 'candidates': candidates}, cards

    def _try_premodern_tiebreak(self, upright_rgb, search, ocr):
        """
        Attempt to resolve a pre-modern (1993/1997/2003) same-card tie using border color,
        full-width bottom collector number ('N/NNN'), and set-symbol ("collection shield") matching.
        Returns (tie_decision, card) when resolved, else None. Never raises.
        """
        try:
            tie_picture, tie_cards = self._tied_picture_evidence(search)
            if tie_picture is None:
                return None
            pool, fail_reason = premodern_tie_pool(tie_picture)
            if pool is None:
                return None

            border = set_symbol.classify_border(upright_rgb)
            work_pool = pool
            if border in ('white', 'black', 'gold') and all(c.get('border_color') for c in work_pool):
                matched = [c for c in work_pool if (c.get('border_color') or '').lower() == border]
                if 0 < len(matched) < len(work_pool):
                    work_pool = matched

            bottom_number = ''
            if ocr is not None:
                try:
                    bottom_number = set_symbol.read_bottom_number(ocr, upright_rgb)
                except Exception as e:
                    logger.debug(f"Pre-modern tiebreak: bottom strip OCR failed ({e})")

            shield_pool = work_pool
            if bottom_number and len(work_pool) >= 2:
                norm = plain_number(bottom_number).lower()
                num_matched = [c for c in work_pool if c.get('number') and _premodern_printed_number(c['number']) == norm]
                if 1 < len(num_matched) < len(work_pool):
                    shield_pool = num_matched

            shield_evidence = {'shields': {}, 'shield_pair_max': None, 'no_symbol_in_pool': False}
            if len(shield_pool) >= 2:
                shield_store = self.shields()
                patch_for = shield_store.patch if shield_store is not None else (lambda _pid: None)
                shield_evidence = set_symbol.score_candidates(upright_rgb, shield_pool, patch_for)

            tiebreak = {'border': border, 'bottom_number': bottom_number, **shield_evidence}
            tie_decision = decide_premodern_tie(tie_picture, tiebreak)
            reading_record.note(
                'premodern_tie',
                path=tie_decision['path'],
                source=tie_decision['source'],
                reason=tie_decision['reason'],
                printing_id=tie_decision['printing_id'],
                pool_size=tie_decision['pool_size'],
                border=border,
                bottom_number=bottom_number or None,
                shield_score=None if tie_decision.get('shield_score') is None else round(float(tie_decision['shield_score']), 4),
                shield_lead=None if tie_decision.get('shield_lead') is None else round(float(tie_decision['shield_lead']), 4),
                shield_pair_max=None if shield_evidence['shield_pair_max'] is None else round(float(shield_evidence['shield_pair_max']), 4),
            )
            if tie_decision['path'] == 'tiebreak':
                chosen = tie_cards.get(tie_decision['printing_id'])
                if chosen:
                    return tie_decision, chosen
            return None
        except Exception as e:
            logger.debug(f"Pre-modern tiebreak failed ({e})")
            return None

    # ------------------------------------------------------------------ the live reading (reading.mode: evidence)

    def live_read(self, image, card_image, ocr, foil_net=None, accept_image_alone=False, allow_premodern_tiebreak=False):
        """
        The reading of a capture by its picture and its strip - the live counterpart of lookup, used by Identification only in reading.mode
        'evidence' (docs/plans/READING_REFACTOR_PLAN.md, phase 3), as the FIRST step of a capture's reading (before the full-card OCR and the vision AI).
        image: the capture (RGB); card_image: the flat card (the perspective-corrected one when there is one, else image). BOTH the fingerprint and
        the strip are made of the flat card: a fixed area's `image` is the area as drawn, not a card, and the index was built from whole-card pictures
        (the shadow log hashes the saved capture file, so its numbers for such a station carry that difference). ocr: the LIVE reader (here the read IS the live path - the shadow lookup's isolated reader exists to protect
        the live one from shadow work); foil_net: the foil network, asked only where the OCR read no symbol.
        Returns None when the picture cannot speak (no index, nothing found, or a candidate the card database does not have) and for a decision
        of 'review' - the caller then goes on as it always did; or {'path', 'card' (the database's card of the decided printing), 'strip',
        'finish' (decide_finish's answer), 'similarity', 'lead'}. 'image' (the picture alone) is returned only with accept_image_alone: this parameter defaults to False, but Identification passes the setting, which is ON by default (config.yaml; it was off for part of 2026-10-20 because a printing newer than the index with an unreadable strip can still be added by it - the guards in Identification._read_by_picture and PrintingCheck now cover that).
        Raises nothing the caller must handle except what the OCR reader raises.
        """
        card_image = image if card_image is None else card_image
        search = self._search(card_image)
        if search is None:
            return None
        # Which way up to read the strip. The search always names a winner, even when both orientations look like nothing much, and on 2026-11-23 it turned 6 of 36
        # upright cards over by a lead of 0.005 - 0.037. So: the search's way only when it is sure (orientation_established), else as captured - and with OCR, a read
        # that finds no set line is tried the other way, which also brings back a card that really is upside down. The candidates follow the way the strip was read.
        # (OCR off: nothing to check it against, the search decides, as it always did - and the network is asked only when the search is sure, below.)
        read_turned = bool(search['rotated']) if ocr is None or orientation_established(search) else False

        def as_read(turned):
            return cv2.rotate(card_image, cv2.ROTATE_180) if turned else card_image
        # ocr None: the person switched OCR off (to try the picture alone) - no strip is read, not even by the live reader; the foil network is still asked, at a fixed place - but only
        # when the search is sure which way up the card is (the fixed place is the set line on an UPRIGHT card): not sure, no network (net None), and the finish falls back as it always did
        # ... and only for a card that prints a marker at all (marker_expected): the network answers foil / non-foil about whatever is in the box
        net_at_a_fixed_place = foil_net if ocr is not None or (orientation_established(search) and self.marker_expected(search)) else None
        strip = read_strip_evidence(ocr, as_read(read_turned), net_at_a_fixed_place)
        other_strip = None
        if ocr is not None and not search.get('known_upright') and not saw_a_set_line(strip):
            other_way = read_strip_evidence(ocr, as_read(not read_turned), net_at_a_fixed_place)
            if saw_a_set_line(other_way):
                other_strip, strip, read_turned = strip, other_way, not read_turned
            else:
                other_strip = other_way
        search = self._oriented(search, read_turned)
        # Keep the oriented search in CaptureEvidence so subsequent checks (contradicts, disagrees, verdict_of) use the confirmed orientation
        reading_capture.remember('search', card_image, search)
        if bool(search.get('known_upright')) or (ocr is not None and saw_a_set_line(strip)) or orientation_established(search):
            reading_capture.remember('rotated', card_image, bool(search['rotated']))
        if ocr is not None:
            # kept for the capture: the foil marker of a card the full-card OCR then confirms is this strip's symbol / network answer - the same reading
            # foil_marker.read would do again, but of the card turned UPRIGHT (Identification._read_foil_locally)
            reading_capture.remember('strip', card_image, strip)
        picture, cards = self._picture_evidence(search)
        decision = decide_printing(picture, {'number': strip['number'], 'set': strip['set']})
        # The reading log (core/reading/record.py: data/logs/reading.jsonl) - what the picture and the strip said and what rule A2 answered, and below, by
        # its name, the guard that refused the decision. Written into the record of the capture being read, if there is one; it changes nothing here.
        lead = None if decision['lead'] is None else round(float(decision['lead']), 4)
        reading_record.note('picture', rotated=bool(search['rotated']), lead=lead,
                            candidates=[{'id': c['id'], 'set': c['set'], 'number': c['number'], 'similarity': round(c['similarity'], 4)} for c in picture['candidates']])
        reading_record.note('strip', number=strip['number'], set=strip['set'], symbol=strip['symbol'],
                            net=None if strip['net'] is None else round(float(strip['net']), 4))
        reading_record.note('decision', path=decision['path'], printing_id=decision['printing_id'], lead=lead,
                            similarity=None if decision['similarity'] is None else round(decision['similarity'], 4))
        # May the server add it on this evidence? The guards are a pure function (core/reading/decide.accept_printing, with its own case file) on facts gathered here:
        # every lookup is done in this method, the function only compares. The index's coverage of the card data is folded into accept_image_alone by the caller
        # (Identification._read_by_picture: the picture alone only while PrintingCheck.missing_printings is 0), so it is given as covered here. The floors are read
        # at call time (this module's IMAGE_MIN_SIMILARITY / STRONG_MIN_SIMILARITY, which tests and the measurement scripts set).
        card = cards.get(decision['printing_id']) if decision['printing_id'] is not None else None
        alone = decision['path'] == 'image'
        facts = {'accept_image_alone': bool(accept_image_alone), 'index_covers': True, 'in_data': bool(card), 'ocr_on': ocr is not None,
                 # what the strip's whole line names: looked up only where a guard asks it (the picture alone, when allowed)
                 'strip_names': self._strip_names(search['index'], strip, decision['printing_id']) if alone and accept_image_alone and card else None}
        verdict = accept_printing(decision, facts, {'image_min_similarity': IMAGE_MIN_SIMILARITY, 'strong_min_similarity': STRONG_MIN_SIMILARITY})
        # v2 Cascade -> Fusion: only when phash_rgb_v1 alone could not accept/confirm (~2% of cards) AND a v2 sidecar is loaded
        # Skip when accept_image_alone is off and the strip has no number+set (fusion could only return 'image'/'review', both refused)
        can_rescue = bool(accept_image_alone) or bool(strip['number'] and strip['set'])
        if not (verdict['accepted'] or verdict['needs_ocr']) and can_rescue and getattr(search['index'], 'has_embeddings', False):
            try:
                fused = self._search_fused(card_image, search)
            except Exception as e:
                logger.warning(f"Printing check: v2 embedding fusion failed ({e}) - keeping colour hash verdict")
                fused = None
            if fused is not None:
                if search.get('known_upright'):
                    fused = self._oriented_fused(fused, False)
                elif ocr is not None and saw_a_set_line(strip):
                    fused = self._oriented_fused(fused, read_turned)
                elif ocr is None and orientation_established(search):
                    fused = self._oriented_fused(fused, read_turned)
                fused_rotated = bool(fused['rotated'])
                # If fusion flipped orientation from where the strip/foil box was read, use the other orientation's
                # already-read strip (when OCR is on) or clear it so wrong-end foil evidence is never applied
                if fused_rotated != read_turned:
                    fused_strip = other_strip if other_strip is not None else {'number': '', 'set': '', 'symbol': 'unknown', 'net': None}
                else:
                    fused_strip = strip
                fused_picture, fused_cards = self._picture_evidence(fused)
                fused_decision = decide_printing(fused_picture, {'number': fused_strip['number'], 'set': fused_strip['set']})
                fused_card = fused_cards.get(fused_decision['printing_id']) if fused_decision['printing_id'] is not None else None
                fused_alone = fused_decision['path'] == 'image'
                fused_facts = {'accept_image_alone': bool(accept_image_alone), 'index_covers': True, 'in_data': bool(fused_card), 'ocr_on': ocr is not None,
                               'strip_names': self._strip_names(fused['index'], fused_strip, fused_decision['printing_id']) if fused_alone and accept_image_alone and fused_card else None}
                fused_verdict = accept_printing(fused_decision, fused_facts, {'image_min_similarity': IMAGE_MIN_SIMILARITY, 'strong_min_similarity': STRONG_MIN_SIMILARITY})
                if fused_verdict['accepted'] or fused_verdict['needs_ocr']:
                    search, strip, picture, cards, decision, card, verdict = fused, fused_strip, fused_picture, fused_cards, fused_decision, fused_card, fused_verdict
                    reading_capture.remember('rotated', card_image, bool(search['rotated']))
                    if ocr is not None and fused_rotated != read_turned:
                        reading_capture.remember('strip', card_image, strip)
                    fused_lead = None if decision['lead'] is None else round(float(decision['lead']), 4)
                    reading_record.note('picture', rotated=bool(search['rotated']), lead=fused_lead, v2_fused=True,
                                        candidates=[{'id': c['id'], 'set': c['set'], 'number': c['number'], 'similarity': round(c['similarity'], 4)} for c in picture['candidates']])
                    reading_record.note('decision', path=decision['path'], printing_id=decision['printing_id'], lead=fused_lead, v2_fused=True,
                                        similarity=None if decision['similarity'] is None else round(decision['similarity'], 4))
                else:
                    reading_record.note('decision', v2_tried=True)
        if not (verdict['accepted'] or verdict['needs_ocr']) and decision['path'] == 'review' and allow_premodern_tiebreak:
            if search.get('known_upright') or orientation_established(search):
                tie_result = self._try_premodern_tiebreak(as_read(read_turned), search, ocr)
                if tie_result is not None:
                    tie_decision, tie_card = tie_result
                    tie_facts = {
                        'accept_image_alone': bool(accept_image_alone),
                        'index_covers': True,
                        'in_data': bool(tie_card),
                        'ocr_on': ocr is not None,
                        'strip_names': self._strip_names(search['index'], strip, tie_decision['printing_id']) if accept_image_alone and tie_card else None,
                    }
                    tie_verdict = accept_printing(
                        tie_decision, tie_facts,
                        {'image_min_similarity': IMAGE_MIN_SIMILARITY, 'strong_min_similarity': STRONG_MIN_SIMILARITY},
                    )
                    if tie_verdict['accepted'] or tie_verdict['needs_ocr']:
                        decision, card, verdict = tie_decision, tie_card, tie_verdict
                        tie_lead = None if decision['lead'] is None else round(float(decision['lead']), 4)
                        reading_record.note(
                            'decision', path=decision['path'], printing_id=decision['printing_id'],
                            lead=tie_lead, similarity=round(float(decision['similarity']), 4),
                            tiebreak_source=decision['source'],
                        )
                    elif tie_verdict['refused']:
                        verdict = tie_verdict
        if verdict['refused']:
            reading_record.refuse(verdict['refused'])
        if not (verdict['accepted'] or verdict['needs_ocr']):
            return None             # review, or a guard refused it; needs_ocr: the picture alone with OCR on - Identification._read_by_picture asks the full-card OCR (confirm_by_ocr)
        # The star / dot read in the strip, and the foil network, say the finish only on a printing that PRINTS the marker (marker_on_line: the modern frame - a Codex
        # review of 2026-10-21: the network answered confidently on 53 of 80 old-frame cards, which print none; until 2026-11-25 only from The Lord of the Rings on,
        # which sent every 2014 - 2023 card to review); on another printing only its own finishes count - unknown goes on to the AI's foil check, or review.
        # With OCR off the network was asked at the FIXED place, measured on LTR-on cards only: prints_a_marker there
        marker = marker_on_line(card) if ocr is not None else prints_a_marker(card)
        result = {'path': decision['path'], 'card': card, 'strip': {'number': strip['number'], 'set': strip['set']},
                  'finish': decide_finish(card.get('finishes'), strip['symbol'] if marker else 'unknown', strip['net'] if marker else None),
                  'similarity': decision['similarity'], 'lead': decision['lead'],
                  # which way up the search found the card - the strip above was read turned so; the full-card confirmation reads it so too (_ocr_names)
                  'rotated': bool(search['rotated'])}
        if decision['path'] == 'tiebreak':
            result['tiebreak_source'] = decision['source']
            result['needs_ocr'] = ocr is not None
        return result

    def finish_named_by_strip(self, strip, name):
        """
        The finish of a card whose printing was NOT decided, from its strip: 'foil', 'non-foil' or 'unknown'. Only when the strip's whole line names a printing, that printing
        has the name the OCR read, and it prints a marker (marker_on_line: the foil network answers confidently on older frames too, and is wrong there). The rule is the
        decided card's, decide_finish.
        """
        named = self._strip_printing(strip)
        if named is NO_LINE or named is LOOKUP_FAILED or not named or not name or not marker_on_line(named):
            return 'unknown'
        if not database_names_match(name, {'name': named.get('name'), 'flavor_name': named.get('flavor_name')}):
            return 'unknown'
        finish = decide_finish(named.get('finishes'), strip.get('symbol', 'unknown'), strip.get('net'))['finish']
        return {'foil': 'foil', 'regular': 'non-foil'}.get(finish, 'unknown')

    def _strip_printing(self, strip):
        """
        The printing the strip's whole line (a number AND a set) names - a card dict, None when the card data has no such printing, NO_LINE without a whole line,
        LOOKUP_FAILED when the card database cannot say (_strip_names turns it into what accept_printing takes).
        """
        if not (strip['number'] and strip['set']):
            return NO_LINE
        try:
            return printing_named_by_line(self.database.get_card_by_set_number, strip['set'], strip['number'])    # a letter suffix kept first ("233a")
        except Exception as e:
            logger.debug(f"Printing check: the strip's printing could not be looked up: {e}")
            return LOOKUP_FAILED

    def _strip_names(self, index, strip, chosen_id):
        """
        What the strip's whole line names, as accept_printing takes it (decide.STRIP_NAMES): None without a whole line (a number AND a set), 'lookup_failed' when the card
        database cannot say, 'unknown' for a printing the card data does not have - the sign of a card newer than the card data, in neither the data nor the index (a third Codex
        review of 2026-10-20; measured, scripts/experiments/image_match/unknown_strip.py: 13 of 47 picture-alone decisions had such a strip, all 13 right - OCR misreads of special
        printings - so they go on to the full-card OCR instead), 'unindexed' for one the card data has and the index LACKS (the picture cannot have seen it: its best match is
        another printing's), 'chosen' for the printing decided on, 'indexed_other' for another printing in the index. One lookup.
        """
        named = self._strip_printing(strip)
        if named is NO_LINE:
            return None
        if named is LOOKUP_FAILED:
            return 'lookup_failed'
        if not named:
            return 'unknown'
        if index.row(named['id']) is None:
            return 'unindexed'
        return 'chosen' if named['id'] == chosen_id else 'indexed_other'

    def candidates(self, image_path):
        """
        The printings a capture's picture looks like, nearest first (at most five), for the review screen: [{'id', 'name', 'set', 'set_code', 'number', 'image_uri',
        'finishes', 'similarity'}] - plain Python values, ready for JSON; [] without an index, without the picture, or for a printing the card database
        lacks (left out). Display only: a person picks. The picture is the file as given: for a station that sends a fixed area it is the area as drawn,
        not a flat card (the flat copy is not kept for a review item), so the candidates of such a capture are poorer.
        """
        image = cv2.imread(str(image_path)) if image_path else None
        if image is None:
            return []
        rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        search = self._search(rgb)
        if search is None:
            return []
        picture, cards = self._picture_evidence(search)
        found = []
        for candidate in picture['candidates']:
            card = cards.get(candidate['id'])
            if card:
                found.append({'id': card['id'], 'name': card.get('name'), 'set': card.get('set'), 'set_code': card.get('set_code'), 'number': card.get('number'),
                              'image_uri': card.get('image_uri'), 'back_image_uri': card.get('back_image_uri') or '',
                              'finishes': list(card.get('finishes') or []), 'similarity': round(float(candidate['similarity']), 4)})
        return found

    def has_back(self, printing_id):
        """Whether the loaded image index has a back-face fingerprint for `printing_id`"""
        index = self.index()
        return bool(index is not None and index.has_back(printing_id))

    def contradicts(self, image, printing_id):
        """
        Whether the picture clearly looks like ANOTHER PRINTING OF THE SAME CARD than printing_id: the 'disagree' verdict of the check with kind
        'same_card' - the Secret Lair case (the card prints the set and number of the card it is made from; the OCR reads the printed line and
        confirms the wrong printing, silently). Only that kind: a 'disagree' for another card is, on correctly read cards, mostly a foil's glare or a
        showcase background (0.78% of the OCR-confirmed pictures, 76 of 82 of them other cards, three of the four looked at false alarms) - the
        same_card ones were 6 of 10,568, all genuine (scripts/experiments/image_match/measure_contradiction.py). False without an index.
        """
        result = self.check(image, printing_id)
        return bool(result and result['verdict'] == 'disagree' and result['kind'] == 'same_card')

    def disagrees(self, image, printing_id):
        """
        Whether the picture clearly looks like something else than printing_id, of ANY kind: another printing of the card or another card (the 'disagree'
        verdict). Alone this is a poor reason to doubt an OCR read - on correctly read cards 0.67% (43 of 6,374) disagree, nearly all a foil's glare, a
        showcase background or a printing newer than the index - so it is only asked of a read whose NAME was not read in full (name_only_partly_read),
        where it is what separates the Lightning Strike from the Deadpool Lightning Bolt. False without an index.
        """
        result = self.check(image, printing_id)
        return bool(result and result['verdict'] == 'disagree')

    def verdict_of(self, image, printing_id):
        """
        'agree' / 'weak' / 'disagree' / 'not_indexed' for a capture and a printing the server was told (the vision AI's answer, looked up),
        or None without an index. The check of an AI answer against the picture in reading.mode 'evidence'.
        """
        result = self.check(image, printing_id)
        return result['verdict'] if result else None

    def _against(self, resolved_id, printing):
        """How the lookup's printing stands to the one the server resolved (see lookup)"""
        if resolved_id is None:
            return 'unresolved'
        if printing is None:
            return 'picture_review'
        if printing['id'] == resolved_id:
            return 'same_printing'
        return self._kind(resolved_id, printing['id']) or 'other_card'

    def _kind(self, resolved_id, best_id):
        """'same_card' when the best match is another printing of the resolved card, else 'other_card'"""
        try:
            resolved, best = self.database.get_card_by_id(resolved_id), self.database.get_card_by_id(best_id)
            same = bool(resolved and best and resolved.get('oracle_id') and resolved.get('oracle_id') == best.get('oracle_id'))
        except Exception:
            return None
        return 'same_card' if same else 'other_card'

    # ------------------------------------------------------------------ shadow mode

    def wants_lookup(self, reader, resolved):
        """Whether a capture gets the lookup: reader is what read the card ('light-ocr' or the AI's name), resolved the card found or None"""
        if self.lookup_mode == 'all':
            return True
        if self.lookup_mode == 'off':
            return False
        # 'ai_cases': the vision AI read it, or no card was resolved (whoever read it: an OCR read the database does not know is a card
        # for review too) - the cards the AI is, or would be, needed for
        return resolved is None or reader != card_ocr.READER

    def observe(self, image_path, card, station=None, reader=None, foil=None):
        """
        Shadow mode: look at a capture and the card the server resolved for it (a card dict with 'id'; None when nothing was read or found
        - the cases where the AI gave no answer), in the background. The check compares the picture with that card; the lookup (for the
        captures wants_lookup says) works out what the picture and the strip alone would have answered. reader: what read the card.
        foil: the marker the server read for the capture ('foil', 'non-foil', 'unknown'; None = not given), for the comparison of the finish.
        Returns at once and never raises: the capture goes on whatever happens here.
        """
        if reader in PICTURE_READERS:
            return          # the picture and the strip chose this printing: comparing the picture with it would only compare it with itself
        resolved = card if card and card.get('id') else None
        lookup = self.wants_lookup(reader, resolved)
        if self.mode != 'shadow' or not image_path or (resolved is None and not lookup):
            return
        try:
            self._start()
            self._queue.put_nowait((str(image_path), dict(resolved) if resolved else None, station, reader, lookup, foil))
        except queue.Full:
            pass                          # busy: this one is not looked at
        except Exception as e:
            logger.debug(f"Printing check could not queue a capture: {e}")

    _closed = False

    def close(self):
        """The server's shutdown: stops the worker thread and lets go of the strip reader's process"""
        with self._lock:
            self._closed = True
            thread = self._thread
        if thread is not None:
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
            thread.join(timeout=2)
        close = getattr(self.strip_reader, 'close', None)
        if close:
            close()

    def _start(self):
        with self._lock:
            if self._closed:
                return
            if self._thread is None:
                self._thread = threading.Thread(target=self._work, daemon=True, name="Printing-check")
                self._thread.start()

    def _work(self):
        while True:
            job = self._queue.get()
            if job is None:
                self._queue.task_done()
                return
            try:
                self._look(*job)
            except Exception as e:        # a bad picture, a full disk: written down, never raised (a few times, then silent)
                self._failures += 1
                if self._failures <= 5:
                    logger.warning(f"Printing check failed on {Path(job[0]).name}: {e}")
            finally:
                self._queue.task_done()

    def wait(self, timeout=30):
        """Until what is queued has been looked at (tests, scripts); False if it takes longer than timeout"""
        done = threading.Event()
        threading.Thread(target=lambda: (self._queue.join(), done.set()), daemon=True).start()
        return done.wait(timeout)

    def _look(self, image_path, card, station, reader, lookup, foil=None):
        image = cv2.imread(image_path)
        if image is None:                 # the picture is gone (cleaned up, or a path that does not exist)
            return
        rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        search = self._search(rgb)
        if search is None:
            return
        record = {'time': time.strftime('%Y-%m-%d %H:%M:%S'), 'station': station, 'capture': Path(image_path).name, 'reader': reader,
                  'verdict': None, 'kind': None, 'gap': None, 'lead': None, 'rotated': search['rotated'], 'resolved': None, 'best': None}
        result = self.check(rgb, card['id'], search) if card else None
        best = {}
        if result:
            best = self.database.get_card_by_id(result['best']['id']) or {}
            record.update(verdict=result['verdict'], kind=result['kind'], gap=result['gap'], lead=result['lead'],
                          resolved={'id': card['id'], 'name': card.get('name'), 'set': card.get('set_code'), 'number': card.get('number'),
                                    'similarity': result['resolved_similarity']},
                          best={'id': result['best']['id'], 'name': best.get('name'), 'set': best.get('set_code'),
                                'number': best.get('number'), 'similarity': result['best']['similarity']})
        if lookup:
            strip = self._strip_evidence(rgb, search)       # ONE read of the strip serves the lookup and the finish
            record['lookup'] = self.lookup(rgb, card['id'] if card else None, search, strip)
            record['finish'] = self._finish(card, record['lookup'], strip, foil)
        self._append(record)
        if result and result['verdict'] == 'disagree':
            logger.info(f"Printing check (shadow, nothing changed): {card.get('name')} [{card.get('set_code')} {card.get('number')}] was added, "
                        f"the picture looks like {best.get('name')} [{best.get('set_code')} {best.get('number')}] "
                        f"({result['kind']}, gap {result['gap']:.3f}, {Path(image_path).name})")
        answer = record.get('lookup')
        if answer and answer['against_resolved'] in ('same_card', 'other_card'):
            p, name = answer['printing'], card.get('name') if card else None
            logger.info(f"Printing check (shadow, nothing changed): read by {reader or 'the AI'} as {name} [{card.get('set_code')} {card.get('number')}], "
                        f"the picture and the strip would say {p['name']} [{p['set']} {p['number']}] ({answer['path']}, "
                        f"{answer['against_resolved']}, {Path(image_path).name})")

    def _finish(self, card, answer, strip, foil):
        """
        The finish evidence of a capture, in a field of its own (never part of the lookup's answer). The shadow finish is worked out for the printing the LOOKUP
        selected - never the server's: with the server's printing, a wrongly resolved printing that exists in one finish only would force both finishes to agree and
        hide the disagreement this evidence is there to show. Beside it, the finish the server chose for the card it added (finish_for; the server's own printing)
        and whether the two agree ('same' is None when either side does not say: an unread marker is 'unknown', not 'regular'). When the lookup selected no printing
        (review) there is no shadow finish: 'decision' is None. None without a strip.
        """
        if not strip:
            return None
        printing = None
        if answer and answer.get('printing'):
            printing = self.database.get_card_by_id(answer['printing']['id'])
        decision = decide_finish(printing.get('finishes'), strip['symbol'], strip['net']) if printing else None
        chosen = None
        if card is not None and self.finish_for is not None:
            try:
                chosen = self.finish_for(card, foil or 'unknown')
            except Exception as e:
                logger.debug(f"Printing check: the server's finish could not be worked out: {e}")
        server = None if chosen is None else ('regular' if chosen == 'regular' else 'foil')     # a surge foil is a foil here
        shadow = decision['finish'] if decision else None
        return {'printing': answer['printing']['id'] if printing else None,
                'decision': shadow, 'source': decision['source'] if decision else None, 'symbol': strip['symbol'],
                'net': None if strip['net'] is None else round(strip['net'], 4), 'server': chosen,
                'same': None if server is None or shadow in (None, 'unknown') else server == shadow}

    def _append(self, record):
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            if self.log_file.stat().st_size > LOG_LIMIT:
                self.log_file.replace(self.log_file.with_name(self.log_file.name + '.1'))
        except OSError:
            pass
        with self.log_file.open('a', encoding='utf-8') as f:
            f.write(json.dumps(record, ensure_ascii=False) + '\n')


# ---------------------------------------------------------------------------------------------
# The report (scripts/printing_check_report.py)
# ---------------------------------------------------------------------------------------------

def report(log_file, show=15, out=print):
    """Sums up the shadow log: how many cards, how many agreed, and the latest disagreements (name, printing, what it looks like)"""
    log_file = Path(log_file)
    if not log_file.is_file():
        out(f"No {log_file.name} yet: shadow mode has looked at nothing (is there an image index, and has a card been scanned since?)")
        return
    records = []
    for line in log_file.read_text(encoding='utf-8').splitlines():
        try:
            records.append(json.loads(line))
        except ValueError:
            pass
    out(f"{len(records)} captures looked at ({records[0]['time'] if records else '-'} to {records[-1]['time'] if records else '-'})")

    # --- the check: does the picture look like the printing the server resolved? ---
    checked = [r for r in records if r.get('verdict')]
    verdicts = {}
    for r in checked:
        verdicts[r['verdict']] = verdicts.get(r['verdict'], 0) + 1
    out(f"\nTHE CHECK - {len(checked)} resolved cards: " + ', '.join(f"{n} {v}" for v, n in sorted(verdicts.items(), key=lambda kv: -kv[1])))
    kinds = {}
    for r in checked:
        if r['verdict'] == 'disagree':
            kinds[r['kind']] = kinds.get(r['kind'], 0) + 1
    if kinds:
        out("  disagreements by kind: " + ', '.join(f"{n} {k}" for k, n in kinds.items())
            + "   (other_card: probably a misread; same_card: the printed line names another printing)")
    out(f"  the latest {show} disagreements:")
    for r in [r for r in checked if r['verdict'] == 'disagree'][-show:]:
        a, b = r['resolved'], r['best']
        out(f"    {r['time']} {r['capture']}: added {a['name']} [{a['set']} {a['number']}], the picture looks like {b['name']} [{b['set']} {b['number']}] "
            f"- {r['kind']}, gap {r['gap']:.3f}, lead {r['lead']}{', card upside down' if r['rotated'] else ''}")

    # --- the lookup: what the picture and the strip alone would have answered ---
    looked = [r for r in records if r.get('lookup')]
    if not looked:
        out("\nTHE LOOKUP - none yet (printing_check.lookup in config.yaml: ai_cases, all or off)")
        return
    percent = lambda n, whole: f"{100 * n / whole:.1f}%" if whole else '-'
    ai = [r for r in looked if r.get('reader') != card_ocr.READER]           # the AI read it, or nothing did: where the AI would go
    easy = [r for r in looked if r.get('reader') == card_ocr.READER]
    for title, group in (("cards the AI handled (read by the vision AI, or not read at all)", ai), ("cards the OCR confirmed", easy)):
        if not group:
            continue
        paths = {}
        for r in group:
            paths[r['lookup']['path']] = paths.get(r['lookup']['path'], 0) + 1
        decided = paths.get('strong', 0) + paths.get('image', 0)
        out(f"\nTHE LOOKUP - {title}: {len(group)} compared")
        out(f"  the picture and the strip would add by themselves {decided} ({percent(decided, len(group))}: {paths.get('strong', 0)} strong, "
            f"{paths.get('image', 0)} by the picture alone) and send {paths.get('review', 0)} ({percent(paths.get('review', 0), len(group))}) to review")
        against = {}
        for r in group:
            against[r['lookup']['against_resolved']] = against.get(r['lookup']['against_resolved'], 0) + 1
        out("  against what the server resolved: " + ', '.join(f"{n} {k}" for k, n in sorted(against.items(), key=lambda kv: -kv[1])))
        if against.get('unresolved'):
            unresolved = [r for r in group if r['lookup']['against_resolved'] == 'unresolved']
            added = sum(1 for r in unresolved if r['lookup']['path'] != 'review')
            out(f"  of the {len(unresolved)} nothing was resolved for, the picture and the strip would have added {added}")
    out(f"\n  exit criteria for dropping the AI (written beforehand): about 300 AI-handled cards compared - {len(ai)} so far; at least 85% added by "
        f"the picture and the strip - {percent(sum(1 for r in ai if r['lookup']['path'] != 'review'), len(ai))} so far; at most 0.5% wrong - "
        "that needs the disagreements below judged BY EYE (a disagreement with the AI is not an error of the picture: the AI misreads ~12%)")
    disagreements = [r for r in looked if r['lookup']['against_resolved'] in ('same_card', 'other_card')]
    out(f"  the latest {min(show, len(disagreements))} of the {len(disagreements)} disagreements between the AI / OCR and the picture + strip, to look at:")
    for r in disagreements[-show:]:
        a, p, s = r.get('resolved') or {}, r['lookup']['printing'], r['lookup']['strip']
        out(f"    {r['time']} {r['capture']} (read by {r.get('reader')}): {a.get('name')} [{a.get('set')} {a.get('number')}] -> the picture and the strip say "
            f"{p['name']} [{p['set']} {p['number']}], {r['lookup']['path']}, {r['lookup']['against_resolved']}"
            f"{', strip ' + s['set'] + ' ' + s['number'] if s else ', strip unread'}")


def main(argv=None):
    """scripts/printing_check_report.py [--show N]"""
    import argparse
    from card_scanner.config import Config
    parser = argparse.ArgumentParser(description="What the printing check (shadow mode) has found")
    parser.add_argument('--show', type=int, default=15, help="how many of the latest disagreements to list")
    report(Config.DATA_DIR / 'logs' / 'printing_check.jsonl', parser.parse_args(argv).show)


if __name__ == '__main__':
    main()
