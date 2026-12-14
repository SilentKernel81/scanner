# ============================================================================
# FILE: database.py
# Database management for card data
# ============================================================================
import gzip
import io
import re
import json
import logging
import requests
import sqlite3
import threading
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher, get_close_matches
from card_scanner.core import prices, shop_prices, storage
from card_scanner.config import Config

# Create database logger
logger = logging.getLogger('database')

# Scryfall asks API clients to send a User-Agent and Accept header
SCRYFALL_HEADERS = {'User-Agent': 'CardScanner/1.0', 'Accept': 'application/json'}

# Cards table columns in canonical order (name, SQL type)
CARD_COLUMNS = [
    ('id', 'TEXT PRIMARY KEY'),
    ('name', 'TEXT NOT NULL'),
    ('flavor_name', 'TEXT'),
    ('set_code', 'TEXT'),
    ('set_name', 'TEXT'),
    ('collector_number', 'TEXT'),
    ('rarity', 'TEXT'),
    ('price_usd', 'REAL'),
    ('price_usd_foil', 'REAL'),
    ('image_uri', 'TEXT'),
    ('oracle_text', 'TEXT'),
    ('type_line', 'TEXT'),
    ('colors', 'TEXT'),
    ('mana_cost', 'TEXT'),
    # Printing treatment (from Scryfall). JSON arrays are stored as text.
    ('border_color', 'TEXT'),
    ('frame', 'TEXT'),
    ('frame_effects', 'TEXT'),
    ('full_art', 'INTEGER DEFAULT 0'),
    ('promo_types', 'TEXT'),
    ('finishes', 'TEXT'),
    ('released_at', 'TEXT'),
    # Lowercase, accent-free names for searching ("Fíli" -> "fili"), see search_key()
    ('name_search', 'TEXT'),
    ('flavor_search', 'TEXT'),
    # Deck building (from Scryfall; empty until the card data is downloaded again).
    # oracle_id is the same for every printing of a card; JSON is stored as text.
    ('oracle_id', 'TEXT'),
    ('cmc', 'REAL'),
    ('color_identity', 'TEXT'),
    ('legalities', 'TEXT'),
    ('keywords', 'TEXT'),
    # Scryfall's other prices (since 2026-10-23; empty until the card data is downloaded again). At the end, not beside
    # price_usd: an older file gets them by ALTER TABLE ... ADD COLUMN, which appends. Etched: the price of an etched foil,
    # the only one an etched-only printing has. EUR: Cardmarket's, as Scryfall gives it - kept for a choice of price source
    # (docs/plans/PRICE_SOURCES_PLAN.md), read by nothing yet
    ('price_usd_etched', 'REAL'),
    ('price_eur', 'REAL'),
    ('price_eur_foil', 'REAL'),
    # The prices shown and counted: the chosen source's, copied from the columns above (prices.apply_sql; since
    # 2026-10-24). Everything that reads a price reads these three - never price_usd & co., which stay each source's own
    ('price', 'REAL'),
    ('price_foil', 'REAL'),
    ('price_etched', 'REAL'),
    # Where the printing can be played, as Scryfall says (JSON: ["paper", "arena", "mtgo"]; since 2026-10-29, empty until
    # the card data is downloaded again; at the end, as ALTER TABLE appends). A card's rarity is its Arena printing's when
    # it has one (_CARD_RARITY): the wildcard that crafts it - Bloom Tender is rare on paper, mythic in Arena
    ('games', 'TEXT'),
    # A creature's (or Vehicle's) power and toughness, as Scryfall writes them: text, since they can be "*", "1+*" or "X"
    # (since 2026-11-11, empty until the card data is downloaded again; at the end, as ALTER TABLE appends). A card with
    # faces has them on its front face (_face_fields)
    ('power', 'TEXT'),
    ('toughness', 'TEXT'),
    # More of Scryfall's card (since 2026-11-11, empty until the card data is downloaded again; at the end, as ALTER TABLE
    # appends): a planeswalker's loyalty and a battle's defense (text, like power: "X"; the front face's on a card with
    # faces), the mana it can make (JSON: ["G"], ["B", "G", "R", "U", "W"] - a mana creature, a rock, a land), its rank by
    # how many EDHREC decks play it (1 = the most; NULL for a card no Commander deck plays), Scryfall's layout ("normal",
    # "transform", "adventure", "token" ...), whether it is a Commander Game Changer (the brackets), and its MTG Arena id
    ('loyalty', 'TEXT'),
    ('defense', 'TEXT'),
    ('produced_mana', 'TEXT'),
    ('edhrec_rank', 'INTEGER'),
    ('layout', 'TEXT'),
    ('game_changer', 'INTEGER DEFAULT 0'),
    ('arena_id', 'INTEGER'),
    # The front face's search name ("delver of secrets" for Delver of Secrets // Insectile Aberration; name_search for a
    # card with one face): a deck list names a double-faced card by its front, and this finds it by an index (since
    # 2026-11-11, filled from the names by the start's migration - no download needed)
    ('face_name_search', 'TEXT'),
    # The back face's normal image URI on a double-faced card (card_faces[1]['image_uris']['normal']; NULL for
    # single-faced cards, empty until the card data is downloaded again; at the end, as ALTER TABLE appends)
    ('back_image_uri', 'TEXT'),
]
CARD_COLUMN_NAMES = [name for name, _ in CARD_COLUMNS]

# The formats only MTG Arena has: a card legal, restricted or banned in one of them exists on Arena. "timeless" alone covers
# nearly all of it; the others are a safety net for a card data from before timeless existed. What games.mtg_decks.on_arena
# goes by, and the deck search's sign of an Arena card in a card data from before Scryfall's "games" was stored
ARENA_FORMATS = ('timeless', 'historic', 'brawl', 'standardbrawl', 'alchemy', 'explorer')

REVERSIBLE_FIELDS = ('type_line', 'cmc', 'mana_cost', 'colors', 'oracle_text', 'power', 'toughness', 'loyalty', 'defense',
                     'oracle_id')


def front_name_key(name):
    """The search key of a name's front face ("Delver of Secrets // Insectile Aberration": "delver of secrets")"""
    return search_key((name or '').split(' // ')[0])


def unrepeated_name(name):
    """
    A name whose first part comes again, cut where it does - Scryfall's name of a reversible printing as the card's:
    "Ajani Goldmane // Ajani Goldmane" -> "Ajani Goldmane", "Bloomvine Regent // Claim Territory // Bloomvine Regent" ->
    "Bloomvine Regent // Claim Territory". None for any other name. What the import names those printings
    (_reversible_as_its_card), and what a look-up falls back on for a name written Scryfall's way (a deck list or a
    collection file from another site) - only when the name as written is no card: "Angel // Angel" is a token's own
    """
    parts = (name or '').split(' // ')
    if parts[0] and parts[0] in parts[1:]:
        return ' // '.join(parts[:parts.index(parts[0], 1)])
    return None


def _reversible_as_its_card(card):
    """
    A reversible card (Secret Lair's two-sided printings: the same card on both sides, other art) as the card it is.
    Scryfall names it twice over ("Ajani Goldmane // Ajani Goldmane"; an omen's "Bloomvine Regent // Claim Territory //
    Bloomvine Regent") and keeps its type, mana value, cost, colours and text only on the faces - stored as they came,
    107 printings were "cards" of their own beside the real one, with no type, mana value or text (two "Ajani
    Goldmane" in a search). The name: its parts up to where the first comes again; the rest: the front face's.
    Any other card is returned as it is.
    """
    faces = card.get('card_faces') or []
    if card.get('layout') != 'reversible_card' or not faces:
        return card
    name = unrepeated_name(card.get('name')) or faces[0].get('name') or card.get('name')
    front = faces[0]
    return {**card, 'name': name, **{key: front[key] for key in REVERSIBLE_FIELDS if key in front and key not in card}}


def _legal_somewhere(legalities):
    """1 for a card legal (restricted, banned) somewhere, 0 for one legal nowhere ('{}': a token) - NULL, a card data from
    before legalities were stored, counts as legal"""
    return 0 if legalities == '{}' else 1


def _face_fields(card):
    """
    A card's rules text, mana cost, colours, power and toughness, also when Scryfall keeps them on its faces.
    Scryfall leaves a field out at the top of a card with faces (adventure, split, flip, transform, modal double-faced ...)
    when it differs between them: the text always, and for two-sided cards the cost and colours too - stored as they
    came, each one of those 2,500 printings had no text and many no cost or colour (Gandalf, Goblins' Bane // Flameshape).
    Then: the faces' texts and costs joined with " // " (as their names are), and the front face's colours, power,
    toughness, loyalty and defense - what the card is in the hand, the library and the deck (Ajani, Nacatl Pariah is white; only his back is
    also red). A field at the top is always taken as it is.
    """
    faces = card.get('card_faces') or []

    def joined(key):
        if card.get(key) is not None:
            return card[key]
        parts = [face[key] for face in faces if face.get(key)]
        return ' // '.join(parts) if parts else None

    front = faces[0] if faces else {}
    colors = card['colors'] if 'colors' in card else front.get('colors')
    return {'oracle_text': joined('oracle_text'), 'mana_cost': joined('mana_cost'), 'colors': colors or [],
            **{key: card.get(key, front.get(key)) for key in ('power', 'toughness', 'loyalty', 'defense')}}

# Manual-search treatment filters: key -> SQL condition on the cards table
TREATMENT_FILTERS = {
    'regular': ("COALESCE(border_color, '') != 'borderless' AND COALESCE(full_art, 0) = 0"
                " AND COALESCE(frame_effects, '') NOT LIKE '%\"showcase\"%'"
                " AND COALESCE(frame_effects, '') NOT LIKE '%\"extendedart\"%'"),
    'borderless': "border_color = 'borderless'",
    'showcase': "frame_effects LIKE '%\"showcase\"%'",
    'extendedart': "frame_effects LIKE '%\"extendedart\"%'",
    'fullart': "full_art = 1",
    'retro': "frame IN ('1993', '1997')",
    'etched': "finishes LIKE '%\"etched\"%'",
    'surgefoil': "promo_types LIKE '%\"surgefoil\"%'",
}

# Promo types worth showing as a treatment label
PROMO_TYPE_LABELS = {
    'surgefoil': 'Surge Foil',
    'galaxyfoil': 'Galaxy Foil',
    'textured': 'Textured',
    'serialized': 'Serialized',
}


# Matches that identify the exact printing (safe to add to the inventory without review)
# 'picture' is not a search: it is the printing the picture and the strip decided on (printing_check.live_read, reading.mode 'evidence'), fetched by its
# id - Game.card_by_printing tags it, and nothing else produces it
CONFIRMED_MATCHES = {'set_number', 'name_number', 'name_set_digit', 'picture'}


def collector_number_variants(collector_number):
    """
    Collector numbers a scanned/typed number may correspond to in Scryfall data
    ("0330" -> {"330", "0330", "330s", "0330s"}). Returns an empty set if no digits.
    """
    number_match = re.search(r'(\d+)', collector_number or '')
    if not number_match:
        return set()
    number_str = number_match.group(1)
    base_number = str(int(number_str))  # Remove leading zeros: "0330" -> "330"
    return {base_number, number_str, base_number + 's', number_str + 's'}


def _leading_number(collector_number):
    """Numeric part of a collector number ("0134" -> 134, "401z" -> 401), or None"""
    match = re.search(r'\d+', collector_number or '')
    return int(match.group()) if match else None


def _edit_distance(a, b):
    """Levenshtein distance between two short strings"""
    previous = list(range(len(b) + 1))
    for i, char_a in enumerate(a, 1):
        current = [i]
        for j, char_b in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (char_a != char_b)))
        previous = current
    return previous[-1]


def _digit_distance(read_number, collector_number):
    """
    How many digits a collector number read from a card is off from a printing's: one digit
    misread ("0189" for 0188, "6186" for 0186), dropped ("017" for 0117) or doubled. Compared as
    printed - modern cards show 4 digits with leading zeros - and without the zeros.
    """
    read = re.search(r'\d+', read_number or '')
    actual = _leading_number(collector_number)
    if not read or actual is None:
        return None
    read, actual = read.group(), str(actual)
    return min(_edit_distance(read, actual.zfill(4)), _edit_distance(read.lstrip('0') or '0', actual))


def normalize_text(text):
    """Remove accents and diacritics from text for comparison"""
    if not text:
        return text
    # Normalize to NFD (decomposed form) and filter out combining characters
    normalized = unicodedata.normalize('NFD', text)
    return ''.join(c for c in normalized if unicodedata.category(c) != 'Mn')


def search_key(text):
    """Normalize a card name for searching: lowercase, no accents ("Fíli" -> "fili", "Æther" -> "aether")"""
    if not text:
        return None
    return normalize_text(text).lower().replace('æ', 'ae').strip()


def names_match(query, row):
    """
    Loose check that a name read from a card matches a database row: same name, a
    shortened legendary name ("Thanos" / "Thanos, the Mad Titan"), a double-faced
    card's front face, or a close spelling. Checks the flavor name too.
    """
    query_key = search_key(query)
    if not query_key:
        return False
    for full_name in (row['name'], row['flavor_name']):
        for face in (full_name or '').split(' // '):
            key = search_key(face)
            if not key:
                continue
            if key == query_key or key.startswith(query_key) or query_key.startswith(key):
                return True
            if SequenceMatcher(None, query_key, key).ratio() >= 0.6:
                return True
            # A misread short name ("Thands") against a legendary name ("Thanos, the Mad Titan")
            short_name = key.split(',')[0]
            if short_name != key and SequenceMatcher(None, query_key.split(',')[0], short_name).ratio() >= 0.75:
                return True
    return False


def _json_list(value):
    """Decode a JSON array column, tolerating NULL/invalid values"""
    if not value:
        return []
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return []


def _json_dict(value):
    if not value:
        return {}
    try:
        result = json.loads(value)
        return result if isinstance(result, dict) else {}
    except (ValueError, TypeError):
        return {}


class CardDatabase:
    """Manages local card database"""

    def __init__(self, db_file=None):
        self.db_file = db_file or Config.DATABASE_FILE
        self._import_lock = threading.Lock()  # populate_database: one refresh at a time
        self.conn = None
        self._lock = threading.RLock()  # Thread-safe database access
        self._pricing_readers = threading.local()   # card_for_pricing: a read-only connection per thread, no lock
        self._pricing_readers_lock = threading.Lock()
        self._pricing_reader_conns = []
        # Whose prices the shown columns hold (prices.SOURCES); the server sets the saved choice at start (set_price_source)
        self.price_source = prices.DEFAULT_SOURCE
        self.initialize_database()

    def initialize_database(self):
        """Create database tables if they don't exist"""
        logger.info(f"Initializing database: {self.db_file}")
        self.conn = storage.connect(self.db_file)  # WAL, rows by column name - as every manager's

        cursor = self.conn.cursor()
        self._create_cards_table(cursor, if_not_exists=True)

        # Migration: add any columns missing from older databases
        existing_columns = {row['name'] for row in cursor.execute("PRAGMA table_info(cards)").fetchall()}
        for column, column_type in CARD_COLUMNS:
            if column not in existing_columns:
                logger.info(f"Adding {column} column to existing cards table")
                cursor.execute(f"ALTER TABLE cards ADD COLUMN {column} {column_type}")

        if 'price' not in existing_columns:
            # An older file: the shown prices are filled from the default source's (the server applies the chosen one next)
            logger.info("Filling the shown price columns")
            cursor.execute(prices.apply_sql('cards', self.price_source))

        if 'name_search' not in existing_columns:
            logger.info("Filling search name columns")
            self.conn.create_function('search_key', 1, search_key, deterministic=True)
            cursor.execute("UPDATE cards SET name_search = search_key(name), flavor_search = search_key(flavor_name)")

        if 'face_name_search' not in existing_columns:
            # From the names alone: an older file finds double-faced cards by their front at once, before any download
            logger.info("Filling the front faces' search names")
            self.conn.create_function('front_name_key', 1, front_name_key, deterministic=True)
            cursor.execute("UPDATE cards SET face_name_search = front_name_key(name)")

        self._create_card_indexes(cursor)

        # The shops' prices (core/shop_prices.py), empty until the first price update: a shop's source counts 0 priced
        # printings until then, and the shown columns' SQL (prices.apply_sql) can always read the table. A column a newer
        # version adds (a shop, a kind: shop_prices.COLUMNS) is added here, empty until the next price update - without it
        # every source's count (priced_sql, asked for each choice) would fail, and the Prices card with it
        self._create_shop_table(cursor, prices.SHOP_TABLE, if_not_exists=True)
        shop_columns = {row['name'] for row in cursor.execute(f"PRAGMA table_info({prices.SHOP_TABLE})").fetchall()}
        for column in shop_prices.COLUMNS:
            if column not in shop_columns:
                logger.info(f"Adding {column} column to the shops' prices")
                cursor.execute(f"ALTER TABLE {prices.SHOP_TABLE} ADD COLUMN {column} REAL")

        # When each game's card data was downloaded, and the source's own date (update check)
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS card_data_info (
                game TEXT PRIMARY KEY,
                source_updated TEXT,
                downloaded_at TEXT NOT NULL,
                card_count INTEGER
            )
        ''')

        # The inventory table (same file) is created and migrated by inventory.InventoryManager
        self.conn.commit()
        logger.info("Database tables and indexes initialized successfully")

    def _create_cards_table(self, cursor, table='cards', if_not_exists=False):
        """Create the cards table with the canonical column order"""
        columns_sql = ',\n                '.join(f"{name} {column_type}" for name, column_type in CARD_COLUMNS)
        cursor.execute(f'''
            CREATE TABLE {'IF NOT EXISTS ' if if_not_exists else ''}{table} (
                {columns_sql}
            )
        ''')

    def _create_shop_table(self, cursor, table, if_not_exists=False):
        """The shops' prices: a printing's id (as `cards.id`) and a column per shop, kind and finish (shop_prices.COLUMNS)"""
        columns_sql = ', '.join(f'{column} REAL' for column in shop_prices.COLUMNS)
        cursor.execute(f"CREATE TABLE {'IF NOT EXISTS ' if if_not_exists else ''}{table} (id TEXT PRIMARY KEY, {columns_sql})")

    def _create_card_indexes(self, cursor):
        """Create performance indexes on the cards table"""
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_card_name ON cards(name COLLATE NOCASE)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_card_flavor_name ON cards(flavor_name COLLATE NOCASE)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_card_name_search ON cards(name_search)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_card_flavor_search ON cards(flavor_search)')
        # Composite index for exact version lookups
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_card_set_number ON cards(set_code, collector_number)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_card_oracle ON cards(oracle_id)')
        cursor.execute('CREATE INDEX IF NOT EXISTS idx_card_face_name_search ON cards(face_name_search)')
        # No index on rarity or type_line (until 2026-11-11): no query could use them - the type is searched with
        # LIKE '%word%', the rarity is the card's (_CARD_RARITY, by name_search) - and an older file loses them
        cursor.execute('DROP INDEX IF EXISTS idx_card_rarity')
        cursor.execute('DROP INDEX IF EXISTS idx_card_type')

    def get_data_info(self, game):
        """{'source_updated', 'downloaded_at', 'card_count'} of a game's card data, or None"""
        with self._lock:
            row = self.conn.execute('SELECT * FROM card_data_info WHERE game = ?', (game,)).fetchone()
            return dict(row) if row else None

    def set_data_info(self, game, source_updated, card_count):
        with self._lock:
            self.conn.execute('INSERT OR REPLACE INTO card_data_info VALUES (?, ?, ?, ?)',
                              (game, source_updated, datetime.now().isoformat(timespec='seconds'), card_count))
            self.conn.commit()

    # replace_table: the card tables that may be replaced, and how much smaller than the table
    # in use an import may be (a download cut short must not replace a complete catalog)
    CARD_TABLES = {'cards': 'cards_import', prices.SHOP_TABLE: 'shop_prices_import'}
    MIN_SHARE = 0.5

    def replace_table(self, staging, table, create_indexes=None, info=None, also=None):
        """
        Put a freshly filled staging table in place of a card table in one step, so searches
        never see a half-imported table (imports fill `staging`, committing as they go). One
        transaction: the old table is dropped, the new one renamed and indexed, `also(cursor)` run
        (the chosen price source applied to what the new table changes: _reapply_in) and - with info:
        (game, source_updated, card_count) - its card_data_info row written, or, when any of it
        fails, everything stays as it was. Refused before anything is touched: a staging table
        that is missing, empty, has repeated ids, or less than MIN_SHARE of the rows in use.
        """
        if self.CARD_TABLES.get(table) != staging:
            raise ValueError(f"Not a card table and its import table: {table}, {staging}")
        with self._lock:
            self.conn.commit()
            one = lambda sql, *values: self.conn.execute(sql, values).fetchone()
            exists = one("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", staging)
            rows = one(f'SELECT COUNT(*), COUNT(DISTINCT id) FROM {staging}') if exists else (0, 0)
            current = one(f'SELECT COUNT(*) FROM {table}')[0] if one(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", table) else 0
            problem = (f'{staging} is missing' if not exists else f'{staging} is empty' if not rows[0]
                       else 'card ids repeat' if rows[0] != rows[1]
                       else f'only {rows[0]} cards, {current} are in use' if rows[0] < current * self.MIN_SHARE else None)
            if problem:
                # Said in the person's words: this is what Settings shows of a refused update
                what = "The shops' prices" if table == prices.SHOP_TABLE else 'The card data'
                logger.error(f"{what}: import refused ({problem}), {table} is unchanged")
                raise RuntimeError(f"{what} were not replaced: {problem}" if table == prices.SHOP_TABLE
                                   else f"{what} was not replaced: {problem}")
            cursor = self.conn.cursor()
            cursor.execute('BEGIN IMMEDIATE')  # explicit: Python's sqlite3 does not open one for DROP / ALTER
            try:
                cursor.execute(f'DROP TABLE IF EXISTS {table}')
                cursor.execute(f'ALTER TABLE {staging} RENAME TO {table}')
                if create_indexes:
                    create_indexes(cursor)
                if also:
                    also(cursor)
                if info:
                    cursor.execute('INSERT OR REPLACE INTO card_data_info VALUES (?, ?, ?, ?)',
                                   (info[0], info[1], datetime.now().isoformat(timespec='seconds'), info[2]))
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise

    def fetch_scryfall_info(self):
        """Scryfall's bulk data description: download URL, size and updated_at"""
        response = requests.get(Config.SCRYFALL_BULK_URL, headers=SCRYFALL_HEADERS, timeout=30)
        if response.status_code != 200:
            raise Exception("Failed to fetch bulk data info")
        return response.json()

    def download_scryfall_data(self, progress_callback=None):
        """Download latest Scryfall bulk data"""
        if progress_callback:
            progress_callback("Fetching Scryfall bulk data information...")
        
        headers = SCRYFALL_HEADERS
        bulk_info = self.fetch_scryfall_info()
        self.last_download_source = bulk_info.get('updated_at')
        # Scryfall now publishes gzipped JSON Lines (jsonl_download_uri); older API used a JSON array (download_uri)
        download_url = bulk_info.get('jsonl_download_uri') or bulk_info.get('download_uri')
        if not download_url:
            raise Exception(f"Unexpected Scryfall bulk data response: {list(bulk_info.keys())}")
        file_size = (bulk_info.get('compressed_size') or bulk_info.get('size', 0)) / (1024 * 1024)

        if progress_callback:
            progress_callback(f"Downloading card database (~{file_size:.1f} MB)...")

        response = requests.get(download_url, headers=headers, stream=True, timeout=60)
        response.raise_for_status()
        total_size = int(response.headers.get('content-length', 0))
        # Hand the cards back one at a time, decompressed and parsed as they arrive: the whole file
        # (a gigabyte or more as Python objects) is never held at once. Before 2026-10-16 the bytes
        # were joined, decompressed and parsed into one list (~1.5 GB at its peak).
        return self._stream_cards(response, download_url, total_size, progress_callback)

    @staticmethod
    def _stream_cards(response, download_url, total_size, progress_callback=None):
        """A generator of the cards in a Scryfall bulk download (gzipped or plain JSON Lines, or a JSON array)"""
        # The file is gzip as it is (not a Content-Encoding the library would undo): read it raw
        response.raw.decode_content = False
        counted = {'bytes': 0, 'percent': -1}

        class Counting(io.RawIOBase):
            """The response's bytes, counted for the progress messages"""
            def readable(self):
                return True

            def readinto(self, buffer):
                data = response.raw.read(len(buffer))
                buffer[:len(data)] = data
                counted['bytes'] += len(data)
                if total_size > 0 and progress_callback:
                    percent = int(counted['bytes'] * 100 / total_size)
                    if percent != counted['percent']:
                        counted['percent'] = percent
                        progress_callback(f"Download progress: {percent}%")
                return len(data)

        try:
            stream = io.BufferedReader(Counting(), buffer_size=1024 * 1024)
            if stream.peek(2)[:2] == b'\x1f\x8b':  # gzip magic bytes
                stream = gzip.GzipFile(fileobj=stream)
            if '.jsonl' in download_url:
                # Read line by line (a line is a card): decoding the lines whole keeps a multi-byte
                # character that a chunk boundary would split in one piece
                for line in stream:
                    if line.strip():
                        yield json.loads(line)
            else:
                # The older format, one JSON array: no way around reading it whole
                yield from json.loads(stream.read())
        finally:
            response.close()

    def populate_database(self, cards_data, progress_callback=None):
        """Populate database with card data"""
        if progress_callback:
            progress_callback("Populating database with the card data...")
        
        # One refresh at a time: a second one would drop the table the first is filling
        if not self._import_lock.acquire(blocking=False):
            # Also while the shops' prices are being saved (replace_shop_prices: a few seconds) - the same lock
            raise RuntimeError('The card data or the prices are being updated: try again in a moment')
        try:
            return self._populate(cards_data, progress_callback)
        finally:
            self._import_lock.release()

    def _populate(self, cards_data, progress_callback):
        # Filled beside the current table and swapped in at the end (replace_table): scanning
        # keeps working on the old data meanwhile. On a connection of its own - its commits
        # every few thousand rows must not commit whatever else has the shared one open
        importer = storage.connect(self.db_file)
        try:
            cursor = importer.cursor()
            cursor.execute('DROP TABLE IF EXISTS cards_import')
            self._create_cards_table(cursor, table='cards_import')
            importer.commit()
            inserted = self._fill_import(importer, cursor, cards_data, progress_callback)
            # The chosen source's prices into the shown columns BEFORE the swap: the new cards are never seen without them
            applied = self.price_source
            cursor.execute(prices.apply_sql('cards_import', applied))
            importer.commit()
        finally:
            importer.close()

        # The new cards and what is known about them go in together (or neither) - and, if the choice of price source
        # changed during the import (it went to the old table; the new one has the earlier choice's), the choice too: in
        # the swap's transaction, under the lock a change takes (_reapply_in)
        self.replace_table('cards_import', 'cards', self._create_card_indexes,
                           info=('mtg', getattr(self, 'last_download_source', None), inserted),
                           also=lambda cursor: self._reapply_in(cursor, unless=applied))
        if progress_callback:
            progress_callback(f"Database populated with {inserted} cards!")
        return inserted

    def _fill_import(self, importer, cursor, cards_data, progress_callback):
        inserted = 0
        for card in cards_data:
            try:
                # Art cards stay out (their own cards, no collector line to read). Tokens and emblems are in since 2026-10-20: they are
                # collected, and print "T 0001" over the code of the set they came with (card_ocr.prints_token_letter) - the scanner
                # could not find a single one before (a collection scanned in one session had four, none matched)
                if card.get('layout') == 'art_series':
                    continue
                card = _reversible_as_its_card(card)

                # Scryfall sends prices as strings ("0.25") or null
                prices = card.get('prices') or {}
                price = lambda key: float(prices[key]) if prices.get(key) else None
                
                # Double-faced cards keep their images on each face (top-level image_uris is only absent for two-sided cards)
                card_faces = card.get('card_faces') or []
                image_uris = card.get('image_uris') or (card_faces[0].get('image_uris') if card_faces else None) or {}
                image_uri = image_uris.get('normal', '')
                back_uris = (card_faces[1].get('image_uris')
                             if len(card_faces) > 1 and not card.get('image_uris') else None) or {}
                back_image_uri = back_uris.get('normal') or None
                if back_image_uri == image_uri:
                    back_image_uri = None
                faces = _face_fields(card)

                cursor.execute(f'''
                    INSERT OR REPLACE INTO cards_import ({', '.join(CARD_COLUMN_NAMES)})
                    VALUES ({', '.join('?' * len(CARD_COLUMN_NAMES))})
                ''', (
                    card.get('id'),
                    card.get('name'),
                    card.get('flavor_name'),
                    card.get('set'),
                    card.get('set_name'),
                    card.get('collector_number'),
                    card.get('rarity'),
                    price('usd'),
                    price('usd_foil'),
                    image_uri,
                    faces['oracle_text'],
                    card.get('type_line'),
                    json.dumps(faces['colors']),
                    faces['mana_cost'],
                    card.get('border_color'),
                    card.get('frame'),
                    json.dumps(card.get('frame_effects', [])),
                    1 if card.get('full_art') else 0,
                    json.dumps(card.get('promo_types', [])),
                    json.dumps(card.get('finishes', [])),
                    card.get('released_at'),
                    search_key(card.get('name')),
                    search_key(card.get('flavor_name')),
                    card.get('oracle_id') or (card.get('card_faces') or [{}])[0].get('oracle_id'),
                    card.get('cmc'),
                    json.dumps(card.get('color_identity', [])),
                    # Only the formats a card is not "not_legal" in - a tenth of the text
                    json.dumps({name: status for name, status in (card.get('legalities') or {}).items()
                                if status != 'not_legal'}),
                    json.dumps(card.get('keywords', [])),
                    price('usd_etched'),
                    price('eur'),
                    price('eur_foil'),
                    # The shown prices: filled for the whole table by prices.apply_sql before the swap (_populate)
                    None, None, None,
                    json.dumps(card.get('games', [])),
                    faces['power'],
                    faces['toughness'],
                    faces['loyalty'],
                    faces['defense'],
                    json.dumps(card['produced_mana']) if card.get('produced_mana') else None,
                    card.get('edhrec_rank'),
                    card.get('layout'),
                    1 if card.get('game_changer') else 0,
                    card.get('arena_id'),
                    front_name_key(card.get('name')),
                    back_image_uri,
                ))
                
                inserted += 1
                if inserted % 5000 == 0:
                    # Short transactions: the inventory (own connection) can still write
                    importer.commit()
                    if progress_callback:
                        progress_callback(f"Inserted {inserted} cards...")
            
            except Exception as e:
                if progress_callback:
                    progress_callback(f"Error inserting card {card.get('name')}: {e}")
                continue
        
        importer.commit()
        return inserted
    
    def search_card_exact(self, card_name, collector_number=None, set_code=None):
        """
        Search for an exact printing by set code, collector number and name

        Strategy:
        1. Set code + collector number (unique per printing), if the name roughly matches
        2. Name (accent/case-insensitive, or shortened legendary name) + collector number
        3. Name only
        4. Fuzzy name match, then the collector number to pick the printing

        Args:
            card_name: The card name
            collector_number: Optional collector number (e.g., "123", "0330", "123s")
            set_code: Optional set code (e.g., "HOB")

        Returns:
            Card dict if found, None otherwise
        """
        with self._lock:
            logger.info(f"Searching for card: '{card_name}'" + (f" #{collector_number}" if collector_number else "")
                        + (f" [{set_code}]" if set_code else ""))
            cursor = self.conn.cursor()
            key = search_key(card_name)
            number_variants = collector_number_variants(collector_number)
            number_placeholders = ', '.join('?' * len(number_variants))

            # Step 1: Set code + collector number identify the printing exactly
            set_number_row = None
            if set_code and number_variants:
                set_number_row = self._find_by_set_number(set_code, number_variants)
                if set_number_row and names_match(card_name, set_number_row):
                    logger.info(f"Found by set + number: {set_number_row['name']} "
                                f"({set_number_row['set_code']} #{set_number_row['collector_number']})")
                    return self._tagged(set_number_row, 'set_number')
                if set_number_row:
                    logger.warning(f"{set_code} #{collector_number} is '{set_number_row['name']}', not '{card_name}' - searching by name")

            if key and number_variants:
                # Step 2: Name + collector number, then shortened name ("Thanos" for
                # "Thanos, the Mad Titan") or back face ("The Incredible Hulk") + collector number
                escaped_key = storage.escape_like(key)
                for clause, value in (('= ?', key), ("LIKE ? ESCAPE '\\'", escaped_key + '%'),
                                      ("LIKE ? ESCAPE '\\'", f'% // {escaped_key}%')):
                    rows = cursor.execute(f'''
                        SELECT * FROM cards
                        WHERE (name_search {clause} OR flavor_search {clause})
                        AND collector_number IN ({number_placeholders})
                    ''', (value, value, *number_variants)).fetchall()
                    if rows:
                        return self._by_name_number(rows, set_code)

            # Step 3: Name only
            match = self.search_card(card_name, fuzzy=True)

            # Fuzzy matching resolves the name; use the collector number to pick the printing
            if match and number_variants:
                rows = cursor.execute(f'''
                    SELECT * FROM cards WHERE name = ? AND collector_number IN ({number_placeholders})
                ''', (match['name'], *number_variants)).fetchall()
                if rows:
                    return self._by_name_number(rows, set_code)

            # Number didn't match (misread): prefer a printing from the same set, and the
            # printing whose collector number is closest to what was read
            if match and (set_code or number_variants):
                rows = cursor.execute('SELECT * FROM cards WHERE name = ?', (match['name'],)).fetchall()
                wanted_set = (set_code or '').strip().lower()
                in_set = [row for row in rows if row['set_code'] == wanted_set]
                candidates = in_set or rows
                read_number = _leading_number(collector_number)

                def closeness(row):
                    # (distance to the number read, collector number) - lowest wins
                    number = _leading_number(row['collector_number'])
                    if number is None:
                        return (float('inf'), float('inf'))
                    return (abs(number - read_number) if read_number is not None else 0, number)

                if candidates and (in_set or read_number is not None):
                    best = min(candidates, key=closeness)
                    # The name read exactly and exactly one printing of it in the set read one
                    # digit off the number read (a blurry "0188" read as "0189", "0117" read as
                    # "017"): that printing
                    one_off = [row for row in in_set
                               if _digit_distance(collector_number, row['collector_number']) == 1]
                    if match['match'] == 'name' and len(one_off) == 1:
                        return self._tagged(one_off[0], 'name_set_digit')
                    return self._tagged(best, 'name_set' if in_set else 'name')

            # Name not found at all (badly misread): trust the printed set + number
            if not match and set_number_row:
                logger.warning(f"No card named '{card_name}' - using {set_code} #{collector_number}: {set_number_row['name']}")
                return self._tagged(set_number_row, 'set_number_unverified')
            return match

    def _by_name_number(self, rows, set_code):
        """
        The printing for a name + collector number: confirmed ('name_number') only when it is
        the only one. Several sets print the same card under the same number (Solemn Offering
        #33 in M10 and M15, basic lands), and many of those cards carry no set code - then the
        likeliest printing is suggested for review ('name_number_ambiguous'): the set code
        closest to the one read, else the oldest (cards before 2014 have no printed set code)
        """
        if len(rows) == 1:
            logger.info(f"Found name match with collector number: {rows[0]['name']} #{rows[0]['collector_number']}")
            return self._tagged(rows[0], 'name_number')
        wanted_set = (set_code or '').strip().lower()
        best = min(rows, key=lambda row: (_edit_distance(wanted_set, row['set_code'] or '') if wanted_set else 0,
                                          row['released_at'] or ''))
        logger.warning(f"{len(rows)} printings of {best['name']} #{best['collector_number']} "
                       f"({', '.join(sorted({row['set_code'] or '?' for row in rows}))}) - not confirmed")
        return self._tagged(best, 'name_number_ambiguous')

    def _tagged(self, row, match):
        """
        Card dict plus how it was matched: 'set_number' / 'name_number' (the printing is
        confirmed - see CONFIRMED_MATCHES), 'name_set_digit' (confirmed too: the only printing
        of the name in the set read whose number is one digit off the one read),
        'name_number_ambiguous' (several printings share the name and number), 'name_set', 'name', 'fuzzy' or
        'set_number_unverified' (the printed set + number, name not recognized)
        """
        card = self._format_card_result(row)
        card['match'] = match
        return card

    def _find_by_set_number(self, set_code, number_variants):
        """Row for a set code + collector number (any of the number variants), or None"""
        placeholders = ', '.join('?' * len(number_variants))
        return self.conn.execute(f'''
            SELECT * FROM cards WHERE set_code = ? AND collector_number IN ({placeholders}) LIMIT 1
        ''', (set_code.strip().lower(), *number_variants)).fetchone()

    def get_card_by_set_number(self, set_code, collector_number, exact=False):
        """
        Card dict for a set code + collector number, or None. exact: the number as written
        ("M19-128", "12a": from another app's file) instead of what a read number may stand for
        """
        number_variants = [collector_number.strip()] if exact and collector_number \
            else collector_number_variants(collector_number)
        if not set_code or not number_variants:
            return None
        with self._lock:
            row = self._find_by_set_number(set_code, number_variants)
            return self._format_card_result(row) if row else None

    def search_card(self, card_name, fuzzy=True):
        """Search for a card by name or flavor name (case- and accent-insensitive)"""
        key = search_key(card_name)
        if not key:
            return None

        with self._lock:
            cursor = self.conn.cursor()

            # Exact name or flavor name
            result = cursor.execute('''
                SELECT * FROM cards WHERE name_search = ? OR flavor_search = ? LIMIT 1
            ''', (key, key)).fetchone()
            if result:
                return self._tagged(result, 'name')

            # Front face of a double-faced card ("Bruce Banner" -> "Bruce Banner // The Incredible Hulk"), indexed
            result = cursor.execute('''
                SELECT * FROM cards WHERE face_name_search = ?
                ORDER BY COALESCE(legalities, '') = '{}' ASC LIMIT 1
            ''', (key,)).fetchone()
            if result:
                logger.info(f"Found card via front face: {card_name} -> {result['name']}")
                return self._tagged(result, 'name')

            # Back face of a double-faced card ("The Incredible Hulk" -> "Bruce Banner // The Incredible Hulk")
            escaped_key = storage.escape_like(key)
            result = cursor.execute('''
                SELECT * FROM cards WHERE name_search LIKE ? ESCAPE '\\'
                ORDER BY COALESCE(legalities, '') = '{}' ASC LIMIT 1
            ''', (f'% // {escaped_key}',)).fetchone()
            if result:
                logger.info(f"Found card via back face: {card_name} -> {result['name']}")
                return self._tagged(result, 'name')

            # Shortened legendary name ("Thanos" -> "Thanos, the Mad Titan") - fuzzy
            # matching on whole names would prefer unrelated cards like "Thayan Evokers"
            result = cursor.execute('''
                SELECT * FROM cards WHERE name_search LIKE ? ESCAPE '\\' OR flavor_search LIKE ? ESCAPE '\\' LIMIT 1
            ''', (escaped_key + ',%', escaped_key + ',%')).fetchone()
            if result:
                logger.info(f"Found card via shortened name: {card_name} -> {result['name']}")
                return self._tagged(result, 'name')

            # Scryfall's name of a reversible printing ("Ajani Goldmane // Ajani Goldmane"): the card it is
            shorter = unrepeated_name(key)
            if shorter:
                result = cursor.execute('SELECT * FROM cards WHERE name_search = ? LIMIT 1', (shorter,)).fetchone()
                if result:
                    return self._tagged(result, 'name')

            if not fuzzy:
                return None

            # Fuzzy match against names (and individual faces of double-faced cards) sharing the first letters
            candidates = {}
            for prefix_length in (3, 2):
                prefix = storage.escape_like(key[:prefix_length]) + '%'
                rows = cursor.execute('''
                    SELECT DISTINCT name, flavor_name, name_search, flavor_search, face_name_search FROM cards
                    WHERE name_search LIKE ? ESCAPE '\\' OR flavor_search LIKE ? ESCAPE '\\'
                       OR name_search LIKE ? ESCAPE '\\'
                ''', (prefix, prefix, f'% // {prefix}')).fetchall()
                for row in rows:
                    candidates[row['name_search']] = row['name']
                    if row['face_name_search'] and row['face_name_search'] != row['name_search']:
                        candidates.setdefault(row['face_name_search'], row['name'])
                    if ' // ' in (row['name_search'] or ''):
                        for face in row['name_search'].split(' // ')[1:]:
                            if face:
                                candidates.setdefault(face, row['name'])
                    if row['flavor_search']:
                        candidates[row['flavor_search']] = row['name']  # flavor name -> card name
                if len(candidates) >= 50:
                    break

            matches = get_close_matches(key, candidates.keys(), n=1, cutoff=0.6)
            if matches:
                lookup_name = candidates[matches[0]]
                result = cursor.execute('SELECT * FROM cards WHERE name = ? LIMIT 1', (lookup_name,)).fetchone()
                if result:
                    logger.info(f"Found card via fuzzy match: {card_name} -> {lookup_name}")
                    return self._tagged(result, 'fuzzy')

            return None

    def search_cards_by_partial_name(self, partial_name, limit=10):
        """Search for cards with partial name match (searches both name and flavor_name)"""
        key = storage.escape_like(search_key(partial_name) or '')
        with self._lock:
            return self.conn.execute('''
                SELECT name, set_name, COALESCE(price, price_foil, price_etched) AS price FROM cards
                WHERE name_search LIKE ? ESCAPE '\\' OR flavor_search LIKE ? ESCAPE '\\'
                ORDER BY name
                LIMIT ?
            ''', (f'%{key}%', f'%{key}%', limit)).fetchall()

    def _format_card_result(self, row):
        """Format database row as card dict"""
        card = {
            'id': row['id'],
            'name': row['name'],
            'flavor_name': row['flavor_name'],
            'set_code': row['set_code'],
            'set': row['set_name'],
            'number': row['collector_number'],
            'rarity': row['rarity'],
            'price': row['price'] or 0.0,
            'price_foil': row['price_foil'] or 0.0,
            'price_etched': row['price_etched'] or 0.0,
            'image_uri': row['image_uri'],
            'back_image_uri': row['back_image_uri'],
            'oracle_text': row['oracle_text'],
            'type_line': row['type_line'],
            'colors': _json_list(row['colors']),
            'mana_cost': row['mana_cost'] or '',
            'border_color': row['border_color'],
            'frame': row['frame'],
            'frame_effects': _json_list(row['frame_effects']),
            'full_art': bool(row['full_art']),
            'promo_types': _json_list(row['promo_types']),
            'finishes': _json_list(row['finishes']),
            'released_at': row['released_at'],
            'oracle_id': row['oracle_id'],
            'cmc': row['cmc'] or 0.0,
            'color_identity': _json_list(row['color_identity']),
            'legalities': _json_dict(row['legalities']),
            'power': row['power'],
            'toughness': row['toughness'],
            'loyalty': row['loyalty'],
            'defense': row['defense'],
            'produced_mana': _json_list(row['produced_mana']),
            'edhrec_rank': row['edhrec_rank'],
            'layout': row['layout'],
            'game_changer': bool(row['game_changer']),
            'arena_id': row['arena_id'],
        }
        card['treatments'] = self._treatment_labels(card)
        return card

    @staticmethod
    def _treatment_labels(card):
        """Human-readable treatment labels for a formatted card dict"""
        labels = []
        if card['border_color'] == 'borderless':
            labels.append('Borderless')
        if 'showcase' in card['frame_effects']:
            labels.append('Showcase')
        if 'extendedart' in card['frame_effects']:
            labels.append('Extended Art')
        if card['full_art']:
            labels.append('Full Art')
        if card['frame'] in ('1993', '1997'):
            labels.append('Retro Frame')
        if 'etched' in card['finishes']:
            labels.append('Etched')
        labels.extend(label for promo, label in PROMO_TYPE_LABELS.items() if promo in card['promo_types'])
        return labels

    def printing_images(self):
        """(Scryfall id, picture address) of every printing, in id order: what the image index
        (core/image_index.py) is built from. The address is None for a printing without a picture."""
        with self._lock:
            return [(row['id'], row['image_uri']) for row in self.conn.execute('SELECT id, image_uri FROM cards ORDER BY id')]

    def printing_back_images(self):
        """(Scryfall id, back-face picture address) of every double-faced printing that has one, in id order."""
        with self._lock:
            return [(row['id'], row['back_image_uri']) for row in self.conn.execute(
                "SELECT id, back_image_uri FROM cards WHERE COALESCE(back_image_uri, '') != '' ORDER BY id")]

    def printing_frames(self):
        """{Scryfall id: frame} for pre-modern printings (1993 / 1997 / 2003), used by image_index.build to populate the shield sidecar."""
        with self._lock:
            return {row['id']: row['frame'] for row in self.conn.execute("SELECT id, frame FROM cards WHERE frame IN ('1993', '1997', '2003')")}

    def renamed_printings(self):
        """
        {card_id: name} of the printings the import names otherwise than Scryfall does - the reversible ones
        (_reversible_as_its_card: "Ajani Goldmane", not "Ajani Goldmane // Ajani Goldmane"): what was kept by their old name
        takes this one (core/card_names.adopt). Empty for a card data from before layout was stored
        """
        with self._lock:
            return {row['id']: row['name'] for row in self.conn.execute(
                "SELECT id, name FROM cards WHERE layout = 'reversible_card'")}

    def printing_facts(self):
        """
        {Scryfall id: (name, set code, collector number, oracle id, finishes as 'nonfoil,foil', released_at, frame)} of every printing: the little table that goes
        beside the image index to a phone (core/image_index.py: printings_table) - what the decision about a printing (core/reading/decide.py) needs of each candidate,
        and (since 2026-10-21) what printing_check.prints_a_marker needs: whether a printing prints the foil marker at all, for the phone's fixed-place foil reading.
        """
        facts = {}
        with self._lock:
            for row in self.conn.execute('SELECT id, name, set_code, collector_number, oracle_id, finishes, released_at, frame FROM cards'):
                try:
                    finishes = ','.join(json.loads(row['finishes'] or '[]'))
                except (ValueError, TypeError):
                    finishes = ''
                facts[row['id']] = (row['name'], row['set_code'], row['collector_number'], row['oracle_id'], finishes, row['released_at'], row['frame'])
        return facts

    def set_price_source(self, source_id):
        """
        Show and count another source's prices (prices.SOURCES; an unknown id is the default one): one UPDATE of the
        shown columns, about a second for the whole card data. The entries' own prices are the caller's to redo
        (server/card_data.py: reprice_collections). Returns the source's id.
        """
        source_id = source_id if prices.known(source_id) else prices.DEFAULT_SOURCE
        with self._lock:
            # The choice is recorded only once its prices are in: an UPDATE that fails (the file locked past the timeout)
            # leaves the previous source and its prices, never a new choice over the old prices (a Codex review of 2026-10-24)
            try:
                self.conn.execute(prices.apply_sql('cards', source_id))
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise
            self.price_source = source_id
        logger.info(f"Prices shown from {source_id}")
        return source_id

    def replace_shop_prices(self, rows, source_date):
        """
        Put the shops' prices of a new day in place of the ones in use (core/shop_prices.py: {printing id: {column: value}}),
        whole or not at all: filled beside the table in use on a connection of its own, then swapped in with its
        card_data_info row (shop_prices.INFO_KEY) by replace_table - which refuses an import much smaller than the table in
        use. Under the card data's import lock: a card data download applies the chosen source's prices to its new cards
        before its swap (_populate), and must never read a shops' table that changes before that swap. A shop's source in
        use is applied again right after, so the prices shown are the new day's. Returns how many printings got prices.
        """
        if not self._import_lock.acquire(blocking=False):
            raise RuntimeError('The card data is being updated: the prices wait for it')
        try:
            staging = self.CARD_TABLES[prices.SHOP_TABLE]
            importer = storage.connect(self.db_file)
            try:
                cursor = importer.cursor()
                cursor.execute(f'DROP TABLE IF EXISTS {staging}')
                self._create_shop_table(cursor, staging)
                columns = shop_prices.COLUMNS
                cursor.executemany(
                    f"INSERT INTO {staging} (id, {', '.join(columns)}) VALUES ({', '.join('?' * (len(columns) + 1))})",
                    ((card_id, *(values.get(column) for column in columns)) for card_id, values in rows.items()))
                importer.commit()
            finally:
                importer.close()
            # The new day's prices shown, when a shop is the source - in the swap's transaction: if applying them failed
            # after the table and its date were in, the next update would find "the prices of today are the ones in use"
            # and never apply them (a Codex review of 2026-10-24)
            self.replace_table(staging, prices.SHOP_TABLE, info=(shop_prices.INFO_KEY, source_date, len(rows)),
                               also=lambda cursor: self._reapply_in(cursor, kind='shops'))
            return len(rows)
        finally:
            self._import_lock.release()

    def reapply_price_source(self, unless=None, kind=None):
        """
        Copy the chosen source's prices into the shown columns again, after something changed beneath them (a card data
        import, a shops' price update) - unless the choice is `unless`, or not of `kind`. The choice is read under the same
        lock set_price_source changes it under: read before it, a change of source in between would be overwritten with the
        old choice. Returns whether it applied.
        """
        with self._lock:
            applied = self._reapply_in(self.conn.cursor(), unless, kind)
            self.conn.commit()
            return applied

    def _reapply_in(self, cursor, unless=None, kind=None):
        """reapply_price_source's work on a cursor, committing nothing: the caller holds self._lock (so the choice cannot
        change meanwhile) and commits it with the rest of its transaction (replace_table's `also`)"""
        source_id = self.price_source
        if source_id == unless or (kind and prices.source(source_id)['kind'] != kind):
            return False
        cursor.execute(prices.apply_sql('cards', source_id))
        return True

    def shop_priced_printings(self):
        """How many printings have a row in the shops' table (0 before the first price update)"""
        with self._lock:
            return self.conn.execute(f'SELECT COUNT(*) FROM {prices.SHOP_TABLE}').fetchone()[0]

    def buylist_by_ids(self, card_ids):
        """
        {printing id: (regular, foil, etched)} - what Card Kingdom pays for one copy (prices.BUYLIST, MTGJSON's buylist kept
        by the shops' price update; None: no such price), for the printings that have a row. Read when a page asks - the
        collection page's /api/inventory, beside card_details - and never written into an inventory: it is not the value the
        collection is counted at, so no repricing, price change or lock of theirs concerns it. Under self._lock like
        cards_by_ids: never called from inside an inventory's write (card_for_pricing says why that would wait forever)
        """
        result = {}
        ids = [card_id for card_id in dict.fromkeys(card_ids) if card_id]
        columns = ', '.join(prices.BUYLIST['columns'])
        with self._lock:
            for start in range(0, len(ids), 500):  # SQLite's parameter limit
                chunk = ids[start:start + 500]
                for row in self.conn.execute(
                        f"SELECT id, {columns} FROM {prices.SHOP_TABLE} WHERE id IN ({', '.join('?' * len(chunk))})", chunk):
                    result[row['id']] = tuple(row[column] for column in prices.BUYLIST['columns'])
        return result

    def priced_printings(self, source_id):
        """How many printings have a price in that source (prices.priced_sql)"""
        with self._lock:
            return self.conn.execute(prices.priced_sql('cards', source_id)).fetchone()[0]

    def price_currency(self):
        """(currency code, symbol) of the prices shown: ('USD', '$'), ('EUR', '€')"""
        chosen = prices.source(self.price_source)
        return chosen['currency'], chosen['symbol']

    def price_symbol(self):
        return self.price_currency()[1]

    def card_for_pricing(self, card_id):
        """
        A printing by its id, for the price an inventory writes (Game.current_price, InventoryManager._priced) - read
        WITHOUT this object's lock, on a read-only connection of the calling thread's own. The collection is in this file
        too: an inventory asks this while it holds SQLite's write lock, and a change of price source holds self._lock while
        its UPDATE waits for that write lock - through self._lock each would wait for the other until SQLite's timeout
        (a Codex review of 2026-10-24). In WAL a reader waits for no writer; a price read before a change's UPDATE is
        corrected by the repricing that follows it.
        """
        reader = getattr(self._pricing_readers, 'conn', None)
        if reader is None:
            reader = storage.connect_readonly(self.db_file, timeout=10.0, check_same_thread=False)
            self._pricing_readers.conn = reader
            with self._pricing_readers_lock:
                self._pricing_reader_conns.append(reader)
        # fetchall: the statement ends here - a half-read one would keep this reader in an old snapshot (and hold back WAL
        # checkpoints) until its next query
        rows = reader.execute('SELECT * FROM cards WHERE id = ?', (card_id,)).fetchall()
        return self._format_card_result(rows[0]) if rows else None

    def get_card_by_id(self, card_id):
        """Get a single printing by its Scryfall id"""
        with self._lock:
            row = self.conn.execute('SELECT * FROM cards WHERE id = ?', (card_id,)).fetchone()
            return self._format_card_result(row) if row else None

    # ------------------------------------------------------------------------
    # Collection page and deck builder
    # ------------------------------------------------------------------------

    def has_deck_data(self):
        """Whether the card data has mana values, color identities and legalities (card data
        downloaded before deck building existed doesn't, until the next update)"""
        with self._lock:
            return self.conn.execute('SELECT 1 FROM cards WHERE oracle_id IS NOT NULL LIMIT 1').fetchone() is not None

    def cards_by_ids(self, card_ids):
        """{printing id: card} for the ids that exist"""
        result = {}
        ids = [card_id for card_id in dict.fromkeys(card_ids) if card_id]
        with self._lock:
            for start in range(0, len(ids), 500):  # SQLite's parameter limit
                chunk = ids[start:start + 500]
                for row in self.conn.execute(
                        f"SELECT * FROM cards WHERE id IN ({', '.join('?' * len(chunk))})", chunk):
                    result[row['id']] = self._format_card_result(row)
        return result

    def marker_layouts_by_ids(self, card_ids):
        """{printing id: {'released_at', 'frame'}} in one lightweight query for printing_check.marker_expected (no JSON column parsing)"""
        result = {}
        ids = [card_id for card_id in dict.fromkeys(card_ids) if card_id]
        with self._lock:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                for row in self.conn.execute(
                        f"SELECT id, released_at, frame FROM cards WHERE id IN ({', '.join('?' * len(chunk))})", chunk):
                    result[row['id']] = {'released_at': row['released_at'], 'frame': row['frame']}
        return result

    # One row per card name: with a single MAX(), SQLite takes the other columns from the row
    # that has it - the newest ordinary printing: one with an image, then one that exists
    # non-foil (foil-only inserts and collector editions are rarely the copy meant), then the
    # latest release. cheapest: lowest price of any printing
    # A card's rarity, as a deck needs it: the lowest of the four rarities among its printings
    # (common < uncommon < rare < mythic) - a basic land or a common reprinted as a "rare" promo
    # (Forest: g17, pal99, Secret Lair; Banishing Light: f14) is still a common. 'special' and
    # 'bonus' count only for a card that has nothing else. Like 'cheapest': the least it takes to
    # have the card. The printings on MTG Arena come first ('games'), so that a card on Arena has the
    # rarity of the wildcard that crafts it there (decks_api.arena_check): Bloom Tender is rare in its
    # paper sets and mythic in Lorwyn Eclipsed, its only Arena printing. Card data from before the
    # 'games' column has it empty: the lowest of all printings then.
    _CARD_RARITY = """
        (SELECT p.rarity FROM cards p WHERE p.name_search = c.name_search
         ORDER BY COALESCE(p.games, '') LIKE '%"arena"%' DESC,
                  CASE p.rarity WHEN 'common' THEN 0 WHEN 'uncommon' THEN 1 WHEN 'rare' THEN 2
                                WHEN 'mythic' THEN 3 ELSE 4 END LIMIT 1)"""

    _ONE_PER_NAME = """
        SELECT c.*, MAX((CASE WHEN image_uri != '' THEN '1' ELSE '0' END)
                        || (CASE WHEN finishes LIKE '%"nonfoil"%' THEN '1' ELSE '0' END)
                        || COALESCE(released_at, '')) AS _pick,
               (SELECT MIN(COALESCE(p.price, p.price_foil, p.price_etched)) FROM cards p
                WHERE p.name_search = c.name_search) AS cheapest,
               """ + _CARD_RARITY + """ AS card_rarity
        FROM cards c WHERE {where} GROUP BY c.name
    """

    def _named_card(self, row):
        card = self._format_card_result(row)
        card['cheapest'] = row['cheapest'] or 0.0
        # The card's rarity, not the representative printing's (which may be a promo's)
        card['rarity'] = row['card_rarity'] or card.get('rarity')
        return card

    def cards_by_names(self, names):
        """
        {search_key(name): card} - one representative printing per card (the newest), with
        'cheapest': the lowest price among its printings. Names are matched without case or
        accents; a double-faced card also by its front face ("Delver of Secrets")
        """
        keys = [key for key in dict.fromkeys(search_key(name) for name in names) if key]
        result = {}
        with self._lock:
            for start in range(0, len(keys), 500):
                chunk = keys[start:start + 500]
                for row in self.conn.execute(self._ONE_PER_NAME.format(
                        where=f"name_search IN ({', '.join('?' * len(chunk))})"), chunk):
                    result[row['name_search']] = self._named_card(row)
            # A double-faced card by its front face (face_name_search, indexed - it was a LIKE over every row for each name
            # not found). A front that is several cards' (13 of them: the tokens "Angel // Angel" and "Angel // Demon") is the
            # one legal somewhere first, then the newest printing - not whichever the table gave first
            missing = [key for key in keys if key not in result]
            best = {}
            for start in range(0, len(missing), 500):
                chunk = missing[start:start + 500]
                for row in self.conn.execute(self._ONE_PER_NAME.format(
                        where=f"face_name_search IN ({', '.join('?' * len(chunk))}) AND face_name_search != name_search"), chunk):
                    rank = (_legal_somewhere(row['legalities']), row['_pick'] or '')
                    if row['face_name_search'] not in best or rank > best[row['face_name_search']][0]:
                        best[row['face_name_search']] = (rank, row)
            for key, (_rank, row) in best.items():
                result[key] = self._named_card(row)
            # A name written Scryfall's way for a reversible printing ("Ajani Goldmane // Ajani Goldmane", in a list from
            # another site): the card it is - only for a name that is no card as written
            shorter = {unrepeated_name(key): key for key in keys if key not in result and unrepeated_name(key)}
            wanted = list(shorter)
            for start in range(0, len(wanted), 500):
                chunk = wanted[start:start + 500]
                for row in self.conn.execute(self._ONE_PER_NAME.format(
                        where=f"name_search IN ({', '.join('?' * len(chunk))})"), chunk):
                    result[shorter[row['name_search']]] = self._named_card(row)
        return result

    def search_cards(self, text=None, type_text=None, oracle_text=None, identity=None, colors=None,
                     cmc=None, rarity=None, legal_in=None, names=None, exclude_names=None, commander=False,
                     playable_in=None, produces=None, sort=None, limit=60, offset=0):
        """
        Cards (one per name) for the deck builder, by name.

        Args:
            text: part of the name; type_text / oracle_text: part of the type line / rules text
            identity: color letters ("WUB") the card's color identity must fit within
            colors: color letters the card's identity must include ("C" = colorless only)
            cmc: mana value (7 = seven or more)
            legal_in: Scryfall format key ("commander", "modern") the card is legal or restricted in
            names: only these card names (the "owned only" filter)
            exclude_names: not these card names (cards other decks already use)
            commander: only cards that can be a commander (as games.mtg_decks.can_be_commander:
                a legendary creature on the front face, or "can be your commander")
            playable_in: 'paper' or 'arena' - only printings played there (Scryfall's games), and for Arena only cards
                with a say in one of its formats: an Arena deck is not offered Black Lotus (not even Alchemy: Dominaria's,
                which Scryfall lists on Arena), a paper deck no card that exists only in Alchemy
            produces: mana letters ("G", "WU"; "C" colourless) the card must be able to make - mana creatures, rocks, lands
            sort: 'popularity' - by EDHREC's rank (the most played first, cards no Commander deck plays last), else by name
        Cards legal in no format are never offered (tokens, emblems, Un-cards, Planes, Dungeons, playtest cards:
        the card data keeps them for the scanner, which reads them). A card data from before legalities or games
        were stored is not filtered by them.
        Returns:
            (cards, whether there are more)
        """
        # Legal nowhere: '{}' (the import keeps only a card's formats that are not "not_legal"); NULL is a card data
        # from before legalities were stored
        where, params = ["COALESCE(name, '') != ''", "COALESCE(legalities, '') != '{}'"], []
        if playable_in:
            if playable_in not in ('paper', 'arena'):
                raise ValueError(f"Unknown place to play: {playable_in}")
            # games '[]' or NULL: a card data from before it was stored (2026-10-29), or a record without it - not left out
            where.append("(COALESCE(games, '[]') = '[]' OR games LIKE ?)")
            params.append(f'%"{playable_in}"%')
            if playable_in == 'arena':
                # And it has a say in one of Arena's formats (as on_arena): Scryfall's games also lists Arena printings no
                # deck can play - Alchemy: Dominaria's Black Lotus, Time Walk and Ancestral Recall (an event's), legal in
                # no Arena format. NULL legalities: a card data from before they were stored - not left out
                where.append("(legalities IS NULL OR " + ' OR '.join(
                    f"json_extract(legalities, '$.{name}') IN ('legal', 'restricted', 'banned')" for name in ARENA_FORMATS) + ')')
        order, order_params = 'name', []
        if text and search_key(text):
            # The card with exactly this name first, then names starting with it
            key = search_key(text)
            escaped = storage.escape_like(key)
            order = "(name_search = ?) DESC, (name_search LIKE ? ESCAPE '\\') DESC, name"
            order_params = [key, escaped + '%']
            where.append("(name_search LIKE ? ESCAPE '\\' OR flavor_search LIKE ? ESCAPE '\\')")
            params += [f'%{escaped}%'] * 2
        if type_text:
            for word in type_text.split():
                where.append("type_line LIKE ? ESCAPE '\\'")
                params.append(f'%{storage.escape_like(word)}%')
        if oracle_text:
            where.append("oracle_text LIKE ? ESCAPE '\\'")
            params.append(f'%{storage.escape_like(oracle_text)}%')
        if identity is not None:
            for color in 'WUBRG':
                if color not in identity.upper():
                    where.append("COALESCE(color_identity, '') NOT LIKE ?")
                    params.append(f'%"{color}"%')
        if colors:
            if 'C' in colors.upper():
                where.append("color_identity = '[]'")
            for color in colors.upper():
                if color in 'WUBRG':
                    where.append('color_identity LIKE ?')
                    params.append(f'%"{color}"%')
        if cmc is not None:
            where.append('cmc >= ?' if cmc >= 7 else 'cmc = ?')
            params.append(cmc)
        if produces:
            for color in produces.upper():
                if color in 'WUBRGC':
                    where.append('produced_mana LIKE ?')
                    params.append(f'%"{color}"%')
        if sort not in (None, '', 'name', 'popularity'):
            raise ValueError(f"Unknown sort: {sort}")
        if sort == 'popularity':
            # After the exactly named card and the names starting with the text, when there is one
            order = order[:-len('name')] + 'edhrec_rank IS NULL, edhrec_rank, name'
        # The rarity is the CARD's (card_rarity, after the grouping): a filter on the printings
        # ("WHERE rarity = ?") kept any card with one printing of that rarity, and showed that
        # printing - a Forest was a "rare" for its promos, Llanowar Elves a "mythic"
        having, having_params = '', []
        if rarity:
            having, having_params = ' HAVING card_rarity = ?', [rarity]
        if commander:
            front = "CASE WHEN instr(type_line, ' // ') > 0 THEN substr(type_line, 1, instr(type_line, ' // ') - 1) ELSE type_line END"
            where.append(f"(({front} LIKE '%Legendary%' AND {front} LIKE '%Creature%') "
                         "OR COALESCE(oracle_text, '') LIKE '%can be your commander%')")
        if legal_in:
            if not re.fullmatch(r'[a-z]+', legal_in):
                raise ValueError(f"Unknown format: {legal_in}")
            where.append(f"json_extract(legalities, '$.{legal_in}') IN ('legal', 'restricted')")
        if names is not None:
            keys = [search_key(name) for name in names]
            if not keys:
                return [], False
            where.append("name_search IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(keys))
        if exclude_names:
            keys = [search_key(name) for name in exclude_names]
            where.append("name_search NOT IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(keys))
        with self._lock:
            rows = self.conn.execute(
                self._ONE_PER_NAME.format(where=' AND '.join(where)) + having + f' ORDER BY {order} LIMIT ? OFFSET ?',
                (*params, *having_params, *order_params, limit + 1, offset)).fetchall()
        return [self._named_card(row) for row in rows[:limit]], len(rows) > limit

    def find_printings(self, card_name, treatment=None, limit=200):
        """
        List all printings of a card, optionally filtered by treatment

        Args:
            card_name: Card name or flavor name (falls back to fuzzy match)
            treatment: Optional key from TREATMENT_FILTERS (e.g. 'borderless')
            limit: Maximum number of printings to return

        Returns:
            tuple: (resolved_name, printings) - resolved_name is None if the card
            was not found at all; printings may be empty if the treatment filter
            excluded every printing
        """
        with self._lock:
            key = search_key(card_name)
            name_condition = "(name_search = ? OR flavor_search = ?)"
            params = (key, key)

            exact = self.conn.execute(f"SELECT name FROM cards WHERE {name_condition} LIMIT 1", params).fetchone()
            if exact:
                resolved_name = exact['name']
            else:
                # Resolve typos/accents to the real card name
                match = self.search_card(card_name, fuzzy=True)
                if not match:
                    return None, []
                resolved_name = match['name']
                name_condition = "LOWER(name) = LOWER(?)"
                params = (resolved_name,)

            treatment_condition = ""
            if treatment:
                if treatment not in TREATMENT_FILTERS:
                    raise ValueError(f"Unknown treatment: {treatment}")
                treatment_condition = f" AND ({TREATMENT_FILTERS[treatment]})"

            rows = self.conn.execute(f'''
                SELECT * FROM cards
                WHERE {name_condition}{treatment_condition}
                ORDER BY released_at DESC, set_name, CAST(collector_number AS INTEGER)
                LIMIT ?
            ''', (*params, limit)).fetchall()

            return resolved_name, [self._format_card_result(row) for row in rows]

    def get_database_stats(self):
        """Get database statistics"""
        with self._lock:
            cursor = self.conn.cursor()

            # Get total cards
            try:
                cursor.execute('SELECT COUNT(*) FROM cards')
                result = cursor.fetchone()
                total_cards = result[0] if result else 0
            except Exception:
                total_cards = 0

            # Get cards with prices
            try:
                cursor.execute('SELECT COUNT(*) FROM cards WHERE COALESCE(price, price_foil, price_etched) IS NOT NULL')
                result = cursor.fetchone()
                cards_with_prices = result[0] if result else 0
            except Exception:
                cards_with_prices = 0

        return {
            'total_cards': total_cards,
            'cards_with_prices': cards_with_prices
        }

    def close(self):
        """Close database connection and any thread-local pricing readers"""
        with self._pricing_readers_lock:
            readers, self._pricing_reader_conns = self._pricing_reader_conns, []
        for reader in readers:
            try:
                reader.close()
            except sqlite3.Error:
                pass
        with self._lock:
            if self.conn:
                self.conn.close()
                self.conn = None
