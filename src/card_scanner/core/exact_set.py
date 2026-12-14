"""
Decks that count only the copies of their own set (decks.exact_set): which of the copies in the
collection each of them has.

A deck normally counts every copy of a card, by name: any printing, wherever it is. A deck that
is to look like the printed product (a welcome deck) needs the right printing, and its own copy
of it. For such a deck a copy counts when
  - its set is the set of the printing the deck shows for the card, or that set's companion
    ("The Hobbit" / "The Hobbit Eternal", "Star Trek" / "Star Trek Commander": same_release);
  - it is not at a location named after another deck (a deck sorted into its own box);
  - no exact-set deck made earlier has taken it: every copy is given out once, oldest deck first.
"""
COMPANIONS = (' commander', ' eternal')


def _split_companion(set_name):
    """(base name in lower case, whether it ended with a Commander / Eternal companion suffix)"""
    name = (set_name or '').strip().lower()
    for ending in COMPANIONS:
        if name.endswith(ending):
            return name[:-len(ending)].strip(), True
    return name, False


def _companion_of(companion_base, parent_name):
    """Whether `companion_base` (the name before ' Commander' / ' Eternal') names `parent_name`'s
    release: exact match, after a colon ('The Lord of the Rings: Tales of Middle-earth'), or a
    multi-word suffix ('Adventures in the Forgotten Realms', 'Streets of New Capenna')"""
    return (parent_name == companion_base
            or parent_name.endswith(': ' + companion_base)
            or (len(companion_base.split()) >= 2 and parent_name.endswith(' ' + companion_base)))


def same_release(one, other):
    """Whether two sets (names) are the same one, or a set and its Commander / Eternal companion"""
    first, first_companion = _split_companion(one)
    second, second_companion = _split_companion(other)
    if not first or not second:
        return False
    if first == second:
        return True
    if first_companion and not second_companion:
        return _companion_of(first, second)
    if second_companion and not first_companion:
        return _companion_of(second, first)
    return False


def allot(decks, copies, deck_names):
    """
    {deck id: {card key: copies this deck has}} for the exact-set decks of a game.

    decks: [{'id', 'name', 'cards': {card key: {'quantity', 'sets': [set names shown]}}}] -
      a card without a set (a printing the card data does not know) takes copies of any set;
    copies: [{'key', 'set_name', 'location', 'quantity'}], the collection's entries;
    deck_names: the names of all the decks whose boxes are not to be taken from.
    What is returned can be more than a deck wants: the copies it could use.
    """
    named = {name.strip().lower() for name in deck_names}
    piles = {}
    for copy in copies:
        piles.setdefault(copy['key'], []).append(
            {'set_name': copy['set_name'], 'location': (copy['location'] or '').strip().lower(), 'left': copy['quantity']})
    result = {}
    for deck in sorted(decks, key=lambda deck: deck['id']):
        home = deck['name'].strip().lower()
        result[deck['id']] = {}
        for key, card in deck['cards'].items():
            shown_sets = {name.strip().lower() for name in card['sets'] if name}
            usable = [pile for pile in piles.get(key, ())
                      if (pile['location'] == home or pile['location'] not in named)
                      and (not card['sets'] or any(same_release(pile['set_name'], shown) for shown in card['sets']))]
            # Its own box first, then the very set shown before the companion
            usable.sort(key=lambda pile: (pile['location'] != home, (pile['set_name'] or '').strip().lower() not in shown_sets))
            result[deck['id']][key] = sum(pile['left'] for pile in usable)
            wanted = card['quantity']
            for pile in usable:
                taken = min(wanted, pile['left'])
                pile['left'] -= taken
                wanted -= taken
    return result
