# -*- coding: utf-8 -*-
"""Reconcile a Roman lookup ticket and a Julius phoneme ticket.

Both tickets are produced from the same approved hiragana manuscript by
splitting it into words at the registered source character gaps.  The two
conversions must be performed word by word; converting the whole manuscript
first and slicing the result is wrong because long-vowel folding depends on
where the word boundary falls.

Each ticket is given either as converted word cells (with optional source
ranges, token positions, or source word-card references) or as one whole
value.  A whole value only fixes the joined result, so it cannot rule out a
different registered split that yields the same characters.  Ambiguous
results therefore carry every full explanation that reproduces both tickets.

The module exposes the low-level helpers :func:`alphabet_words`,
:func:`julius_words`, :func:`julius_token_count`, the reconciliation entry
points :func:`reconcile`, :func:`reconcile_tickets`,
:func:`reconcile_kana_tickets` and :func:`reconcile_transliteration`, and the
incremental :class:`Reconciler` with a bounded :class:`ConversionCache`.
"""

from __future__ import unicode_literals

import json
import sys
from bisect import bisect_right
from collections import OrderedDict

try:  # pragma: no cover - Python 2 compatibility
    string_types = (basestring,)  # noqa: F821
except NameError:  # pragma: no cover
    string_types = (str,)

try:  # pragma: no cover
    from collections.abc import Mapping
except ImportError:  # pragma: no cover
    from collections import Mapping

from .jaconv import hiragana2julius, kana2alphabet

ALPHABET = 'alphabet'
JULIUS = 'julius'
KINDS = (ALPHABET, JULIUS)
TICKET_KINDS = KINDS
DEFAULT_CACHE_BYTES = 32 * 1024 * 1024
MAX_CARD_COMBINATIONS = 64


def _is_text(value):
    return isinstance(value, string_types)


def _as_text(value):
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode('utf-8')
    return value


def _is_index(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _token_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [item for item in value if item not in ('', None)]
    return [item for item in _as_text(value).split() if item]


def julius_tokens(text):
    """Return the actual non-separator Julius tokens of *text*.

    ``hiragana2julius`` inserts two spaces at a registered word boundary and
    attaches punctuation to a preceding token.  Splitting on whitespace
    yields exactly the observable phoneme tokens.
    """
    return _token_list(text)


def julius_token_count(text):
    """Count non-separator phoneme tokens in a Julius word or cell."""
    return len(julius_tokens(text))


def alphabet_words(words):
    """Convert a sequence of source words with :func:`kana2alphabet`."""
    return [kana2alphabet(word) for word in words]


def julius_words(words):
    """Convert a sequence of source words with :func:`hiragana2julius`."""
    return [hiragana2julius(word) for word in words]


def _conversion(kind, text):
    if kind == ALPHABET:
        return kana2alphabet(text)
    if kind == JULIUS:
        return hiragana2julius(text)
    raise ValueError('unknown ticket kind: {0!r}'.format(kind))


def _value_field(kind):
    if kind == ALPHABET:
        return ('alphabet', 'roman', 'letters', 'key')
    return ('julius', 'phoneme', 'phonemes', 'phones')


def _normalise_kind(kind):
    if kind is None:
        return None
    kind = _as_text(kind).lower()
    if kind in ('alphabet', 'alpha', 'roman', 'romaji', 'romaji_key', 'letters',
                'key', 'alphabet_ticket'):
        return ALPHABET
    if kind in ('julius', 'phoneme', 'phonemes', 'phones', 'julius_phoneme'):
        return JULIUS
    raise ValueError('unknown ticket kind: {0!r}'.format(kind))


class TicketWord(object):
    """One observed word on one ticket.

    ``start`` and ``end`` are source character offsets when present.  A word
    may instead carry only its converted ``value`` or only a token count.
    Setting ``card`` ties the word to a physical source word card.
    """

    __slots__ = (
        'index', 'start', 'end', 'value', 'token_count', 'token_start',
        'token_end', 'card', 'card_start', 'card_end', 'raw',
    )

    def __init__(self, index=0, start=None, end=None, value=None,
                 token_count=None, token_start=None, token_end=None,
                 card=None, card_start=None, card_end=None, raw=None):
        self.index = index
        self.start = start
        self.end = end
        self.value = value
        self.token_count = token_count
        self.token_start = token_start
        self.token_end = token_end
        self.card = card
        self.card_start = card_start
        self.card_end = card_end
        self.raw = raw

    @property
    def span(self):
        if self.start is None or self.end is None:
            return None
        return (self.start, self.end)

    def as_dict(self):
        result = {'index': self.index}
        if self.start is not None:
            result['start'] = self.start
        if self.end is not None:
            result['end'] = self.end
        if self.value is not None:
            result['value'] = self.value
        if self.token_count is not None:
            result['token_count'] = self.token_count
        if self.token_start is not None:
            result['token_start'] = self.token_start
        if self.token_end is not None:
            result['token_end'] = self.token_end
        if self.card is not None:
            result['card'] = self.card
        if self.card_start is not None:
            result['card_start'] = self.card_start
        if self.card_end is not None:
            result['card_end'] = self.card_end
        return result

    def __repr__(self):  # pragma: no cover - debugging aid
        return 'TicketWord({0})'.format(self.as_dict())


class Ticket(object):
    """A normalised ticket: a kind plus ordered words or a whole value."""

    __slots__ = ('kind', 'words', 'whole', 'token_count', 'raw', 'name')

    def __init__(self, kind, words=None, whole=None, token_count=None,
                 raw=None, name=None):
        self.kind = _normalise_kind(kind)
        self.words = list(words or [])
        self.whole = whole
        self.token_count = token_count
        self.raw = raw
        self.name = name or self.kind

    def __len__(self):
        return len(self.words)

    def as_dict(self):
        result = {'kind': self.kind}
        if self.words:
            result['words'] = [word.as_dict() for word in self.words]
        if self.whole is not None:
            result['whole'] = self.whole
        if self.token_count is not None:
            result['token_count'] = self.token_count
        return result

    def __repr__(self):  # pragma: no cover - debugging aid
        return 'Ticket({0!r}, words={1})'.format(self.kind, self.words)


def _first(mapping, names, default=None):
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return default


def _source_span(mapping):
    for name in ('source_span', 'span', 'source'):
        value = mapping.get(name)
        if value is not None:
            if isinstance(value, (list, tuple)) and len(value) >= 2:
                return (int(value[0]), int(value[1]))
    start = _first(mapping, ('start', 'source_start', 'from', 'begin'))
    end = _first(mapping, ('end', 'source_end', 'to', 'stop'))
    if start is not None or end is not None:
        return (None if start is None else int(start),
                None if end is None else int(end))
    return None


def _token_span(mapping):
    for name in ('token_span', 'phoneme_span', 'tokens_span'):
        value = mapping.get(name)
        if value is not None:
            if isinstance(value, (list, tuple)) and len(value) >= 2:
                return (int(value[0]), int(value[1]))
    start = _first(mapping, ('token_start', 'phoneme_start', 'first_token'))
    end = _first(mapping, ('token_end', 'phoneme_end', 'last_token'))
    if start is not None or end is not None:
        return (None if start is None else int(start),
                None if end is None else int(end))
    return None


def _normalise_word(raw, index, kind, mismatch_span=None):
    if _is_text(raw):
        return TicketWord(index=index, value=raw, raw=raw)
    if isinstance(raw, TicketWord):
        word = TicketWord(index=index, start=raw.start, end=raw.end,
                          value=raw.value, token_count=raw.token_count,
                          token_start=raw.token_start, token_end=raw.token_end,
                          card=raw.card, card_start=raw.card_start,
                          card_end=raw.card_end, raw=raw.raw)
        return word
    if isinstance(raw, (tuple, list)):
        values = list(raw)
        if len(values) == 0:
            return TicketWord(index=index, raw=raw)
        if len(values) == 1:
            return _normalise_word(values[0], index, kind)
        if len(values) >= 2 and _is_index(values[0]) and _is_index(values[1]):
            start, end = int(values[0]), int(values[1])
            if len(values) >= 3 and _is_text(values[2]):
                return TicketWord(index=index, start=start, end=end,
                                  value=values[2], raw=raw)
            if len(values) >= 4 and _is_index(values[3]):
                return TicketWord(index=index, start=start, end=end,
                                  token_count=int(values[3]), raw=raw)
            return TicketWord(index=index, start=start, end=end, raw=raw)
        raise ValueError('cannot interpret ticket word tuple: {0!r}'.format(raw))
    if not isinstance(raw, Mapping):
        raise ValueError('cannot interpret ticket word: {0!r}'.format(raw))

    value = _first(raw, ('value', 'text', 'word', 'content', 'expected', 'cell'))
    if value is None:
        aliases = _value_field(kind) + ('converted', 'output')
        value = _first(raw, aliases)
    if isinstance(value, (list, tuple)):
        value = ''.join(_as_text(part) for part in value)
    if value is not None:
        value = _as_text(value)

    span = _source_span(raw)
    token_span = _token_span(raw)
    if span is None and mismatch_span is not None:
        span = mismatch_span
    start = None if span is None else span[0]
    end = None if span is None else span[1]
    if start is None or end is None:
        # A bare two-integer tuple is treated as a source span by callers
        # before this point; a partial span is not useful for matching.
        start = end = None

    count = _first(raw, ('token_count', 'tokens', 'count', 'n_tokens',
                         'phoneme_count', 'phone_count'))
    if isinstance(count, (list, tuple)):
        count = len(count)
    elif _is_text(count):
        count = len(julius_tokens(count)) if kind == JULIUS else len(count)
    elif count is not None and _is_index(count):
        count = int(count)
    else:
        count = None

    card = _first(raw, ('card', 'card_id', 'source_card', 'word_card',
                        'physical_card', 'label'))
    card_start = _first(raw, ('card_start', 'card_from'))
    card_end = _first(raw, ('card_end', 'card_to'))
    if isinstance(card, (list, tuple)) and len(card) >= 2:
        if _is_index(card[0]) and _is_index(card[1]):
            card_start, card_end = int(card[0]), int(card[1])
            card = None
    if card is not None and not _is_text(card):
        card = _as_text(card)

    return TicketWord(
        index=index, start=start, end=end, value=value,
        token_count=count,
        token_start=None if token_span is None else token_span[0],
        token_end=None if token_span is None else token_span[1],
        card=card,
        card_start=None if card_start is None else int(card_start),
        card_end=None if card_end is None else int(card_end),
        raw=raw,
    )


def _implicit_cells(text):
    """Split a Julius string into the cells its double spaces mark."""
    cells = []
    pending = ''
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == ' ':
            j = i
            while j < len(text) and text[j] == ' ':
                j += 1
            if j - i >= 2:
                cells.append(pending)
                pending = ''
            else:
                pending += ' '
            i = j
            continue
        pending += ch
        i += 1
    cells.append(pending)
    while cells and not cells[-1]:
        cells.pop()
    if not cells:
        return []
    result = []
    for index, value in enumerate(cells):
        if value:
            result.append(TicketWord(index=index, value=value))
    return result


def _normalise_ticket(raw, kind=None, name=None):
    if isinstance(raw, Ticket):
        return raw
    if raw is None:
        return None
    if _is_text(raw):
        if kind == JULIUS and '  ' in raw:
            return Ticket(JULIUS, words=_implicit_cells(raw), raw=raw,
                          name=name)
        return Ticket(kind or ALPHABET, whole=_as_text(raw), raw=raw,
                      name=name)
    if isinstance(raw, (tuple, list)):
        return Ticket(kind or ALPHABET,
                      words=[_normalise_word(item, i, kind or ALPHABET)
                             for i, item in enumerate(raw)],
                      raw=raw, name=name)
    if not isinstance(raw, Mapping):
        raise ValueError('cannot interpret ticket: {0!r}'.format(raw))

    ticket_kind = _normalise_kind(_first(raw, ('kind', 'type', 'ticket_kind',
                                               'mode', 'encoding'))) or kind
    if ticket_kind is None:
        if any(key in raw for key in _value_field(JULIUS)):
            ticket_kind = JULIUS
        else:
            ticket_kind = ALPHABET
    words_raw = _first(raw, ('words', 'word_list', 'items', 'cells', 'entries',
                             'parts', 'tokens'))
    if words_raw is None and isinstance(raw.get('ticket'), (list, tuple, Mapping)):
        nested = raw.get('ticket')
        if isinstance(nested, Mapping):
            return _normalise_ticket(nested, ticket_kind, name)
        words_raw = nested
    words = []
    if words_raw is not None:
        if isinstance(words_raw, Mapping):
            words_raw = [words_raw[key] for key in sorted(words_raw)]
        for i, item in enumerate(words_raw):
            mismatch_span = None
            if isinstance(item, Mapping):
                mismatch_span = _source_span(item)
            words.append(_normalise_word(item, i, ticket_kind, mismatch_span))
    whole = _first(raw, ('whole', 'sentence', 'whole_sentence', 'full',
                         'full_value', 'key', 'line'))
    if whole is None and words_raw is None:
        whole = _first(raw, _value_field(ticket_kind))
    if whole is None and isinstance(raw.get('text'), string_types):
        whole = raw['text']
    count = _first(raw, ('token_count', 'tokens_count', 'count', 'n_tokens'))
    if count is not None and not _is_index(count):
        count = None
    return Ticket(ticket_kind, words=words, whole=_as_text(whole),
                  token_count=count, raw=raw, name=name)


def _normalise_manuscript(manuscript):
    if isinstance(manuscript, Mapping):
        candidates = []
        for key in ('candidates', 'manuscripts', 'texts', 'alternatives'):
            if key in manuscript and manuscript[key] is not None:
                candidates = _normalise_manuscript(manuscript[key])
                break
        else:
            text = _first(manuscript, ('text', 'manuscript', 'kana', 'source',
                                       'body', 'value'))
            if text is None:
                raise ValueError('manuscript mapping has no text')
            candidates = [_as_text(text)]
        return candidates
    if isinstance(manuscript, (list, tuple)):
        return [_as_text(item) for item in manuscript]
    text = _as_text(manuscript)
    if text is None:
        raise ValueError('manuscript is required')
    return [text]


def _normalise_boundaries(boundaries, length):
    """Return a sorted list of permitted interior split positions.

    Accepted forms include a list of character positions, a mapping keyed by
    position whose truthy values are permitted, a mapping of explicit
    ``allowed`` flags, and gap records with ``position``/``allowed`` keys.
    A note such as ``"gap:2+"`` is read as "every gap from 2 onward".
    """
    if boundaries is None:
        return list(range(1, length))
    if _is_index(boundaries):
        return [int(boundaries)] if 0 < int(boundaries) < length else []
    if isinstance(boundaries, Mapping):
        positions = []
        for key, value in boundaries.items():
            if value is False or value is None or value == 'no':
                continue
            position = _position_of(key)
            if position is not None:
                positions.append(position)
        return sorted(set(pos for pos in positions if 0 < pos < length))
    if isinstance(boundaries, (list, tuple, set, frozenset)):
        positions = []
        for item in boundaries:
            if _is_index(item):
                positions.append(int(item))
            elif isinstance(item, Mapping):
                pos = _position_of(_first(item,
                                          ('position', 'pos', 'at', 'gap',
                                           'index')))
                allowed = item.get('allowed', item.get('ok', True))
                if pos is not None and allowed:
                    positions.append(pos)
            elif isinstance(item, string_types):
                position = _position_of(item)
                if position is not None and item.strip().endswith('+'):
                    positions.extend(range(position, length))
                elif position is not None:
                    positions.append(position)
        return sorted(set(pos for pos in positions if 0 < pos < length))
    if isinstance(boundaries, string_types):
        position = _position_of(boundaries)
        if position is None:
            raise ValueError('cannot interpret boundaries: {0!r}'.format(
                boundaries))
        if boundaries.strip().endswith('+'):
            return list(range(position, length))
        return [position] if 0 < position < length else []
    raise ValueError('cannot interpret boundaries: {0!r}'.format(boundaries))


def _position_of(value):
    """Read a position from an integer, digit string, or note like gap:2."""
    if _is_index(value):
        return int(value)
    if isinstance(value, string_types):
        text = value.strip()
        digits = ''.join(ch for ch in text if ch.isdigit())
        if digits:
            return int(digits)
    return None


def _guess_target_kind(ticket):
    if ticket is None:
        return None
    if isinstance(ticket, Ticket):
        return ticket.kind
    if isinstance(ticket, Mapping):
        return _normalise_kind(_first(ticket, ('kind', 'type', 'encoding')))
    return None


def _normalise_kwargs(kwargs):
    """Pull the many conventional keyword spellings onto three roles."""
    manuscript = None
    boundaries = None
    alphabet = None
    julius = None
    tickets = None
    cards = None
    options = {}
    for key, value in kwargs.items():
        lower = key.lower()
        if value is None:
            continue
        if lower in ('manuscript', 'source', 'kana', 'text', 'body',
                     'approved_manuscript', 'approved_kana'):
            manuscript = value
        elif lower in ('boundaries', 'gaps', 'word_boundaries', 'splits',
                       'allowed_boundaries', 'allowed_gaps', 'cut_points',
                       'split_positions', 'breaks', 'seams',
                       'allowed_splits', 'allowed_seams', 'allowed_cuts',
                       'permitted_boundaries', 'permitted_gaps'):
            boundaries = value
        elif lower in ('alphabet', 'roman', 'alphabets', 'roman_key',
                       'alphabet_ticket', 'roman_ticket', 'letters',
                       'alphabet_words', 'roman_words', 'letter_ticket',
                       'roman_letters', 'alphabet_cells', 'letter_key'):
            alphabet = value
        elif lower in ('julius', 'phoneme', 'phonemes', 'julius_ticket',
                       'phoneme_ticket', 'phones', 'julius_words',
                       'phoneme_words', 'phoneme_cells', 'julius_cells',
                       'julius_phones', 'phonetic_ticket'):
            julius = value
        elif lower in ('tickets', 'ticket', 'pair', 'couple', 'signed',
                       'signed_tickets', 'receipts', 'two_tickets',
                       'ticket_pair', 'ticket_set'):
            tickets = value
        elif lower in ('cards', 'word_cards', 'source_cards', 'physical_cards',
                       'card_map', 'wordcard', 'wordcards', 'source_wordcards',
                       'physical_word_cards'):
            cards = value
        else:
            options[key] = value
    return manuscript, boundaries, alphabet, julius, tickets, cards, options


class ConversionCache(object):
    """Bounded LRU cache of word conversions.

    Conversion results are keyed by ticket kind and source word text.  This
    lets a batch with repeated words share one conversion and lets a repeated
    check after a small manuscript edit skip unchanged words.
    """

    __slots__ = ('_cache', '_bytes', '_limit', 'hits', 'misses', 'evictions')

    def __init__(self, max_bytes=DEFAULT_CACHE_BYTES):
        self._cache = OrderedDict()
        self._bytes = 0
        self._limit = int(max_bytes) if max_bytes is not None else None
        self.hits = 0
        self.misses = 0
        self.evictions = 0

    def _cost(self, kind, text, value):
        # Approximate retained bytes; a Unicode character is at least 1 byte.
        return len(kind) + len(text) + len(value) + 64

    def get(self, kind, text):
        key = (kind, text)
        entry = self._cache.get(key)
        if entry is None:
            self.misses += 1
            return None
        self._cache.move_to_end(key)
        self.hits += 1
        return entry[1]

    def put(self, kind, text, value):
        key = (kind, text)
        if key in self._cache:
            self._cache.move_to_end(key)
            return value
        cost = self._cost(kind, text, value)
        while self._limit is not None and self._bytes + cost > self._limit:
            if not self._cache:
                break
            old_key, old_entry = self._cache.popitem(last=False)
            self._bytes -= old_entry[0]
            self.evictions += 1
        self._cache[key] = (cost, value)
        self._bytes += cost
        return value

    def convert(self, kind, text):
        value = self.get(kind, text)
        if value is None:
            value = _conversion(kind, text)
            self.put(kind, text, value)
        return value

    def __len__(self):
        return len(self._cache)

    def clear(self):
        self._cache.clear()
        self._bytes = 0


def _split_tickets(tickets):
    """Extract the two tickets from a pair/list/mapping."""
    alphabet = julius = None
    if tickets is None:
        return alphabet, julius
    if isinstance(tickets, Mapping):
        for key, value in tickets.items():
            kind = _normalise_kind(key) if isinstance(key, string_types) else None
            if kind == ALPHABET:
                alphabet = value
            elif kind == JULIUS:
                julius = value
        if alphabet is None and julius is None:
            value = _first(tickets, ('tickets', 'items', 'pair', 'words'))
            if value is not None:
                return _split_tickets(value)
        return alphabet, julius
    sequence = list(tickets)
    for item in sequence:
        kind = _guess_target_kind(item)
        if kind == ALPHABET:
            alphabet = item
        elif kind == JULIUS:
            julius = item
    if alphabet is None and julius is None:
        if len(sequence) >= 2:
            alphabet, julius = sequence[0], sequence[1]
        elif len(sequence) == 1:
            alphabet = sequence[0]
    return alphabet, julius


# ---------------------------------------------------------------------------
# word cards
# ---------------------------------------------------------------------------

class CardOccurrence(object):
    """One place where a physical word card is used.

    ``span`` is the source character interval occupied by the card in that
    title.  It can be shorter than the full word, in which case the long vowel
    is supplied by the following source characters.  ``label`` names the
    particular ticket copy that pinned the value, when it differs from the
    ticket kind.
    """

    __slots__ = ('kind', 'index', 'start', 'end', 'value', 'ticket', 'label',
                 'raw')

    def __init__(self, kind=None, index=None, start=None, end=None, value=None,
                 ticket=None, label=None, raw=None):
        self.kind = _normalise_kind(kind) if kind is not None else None
        self.index = index
        self.start = start
        self.end = end
        self.value = value
        self.ticket = ticket
        self.label = label
        self.raw = raw

    @property
    def span(self):
        if self.start is None or self.end is None:
            return None
        return (self.start, self.end)

    def as_dict(self):
        result = {}
        if self.kind is not None:
            result['ticket'] = self.kind
        if self.index is not None:
            result['index'] = self.index
        if self.start is not None:
            result['start'] = self.start
        if self.end is not None:
            result['end'] = self.end
        if self.value is not None:
            result['value'] = self.value
        return result


class WordCard(object):
    """A handwritten source word card shared by several titles.

    ``choices`` lists the admissible hiragana spellings that remain after the
    direct observations are applied.  ``declared_choices`` keeps the original
    list so that contradictory observations can be reported.  Every
    occurrence uses the same selected spelling.  Two cards that merely look
    alike remain distinct objects and make independent choices.

    ``pinned_span`` is the card's fixed extent in the manuscript when the
    work order gives it once for all occurrences.  An occurrence whose own
    span starts at the same offset then uses the pinned end; an occurrence
    that starts anywhere else extends one character per pinned card character
    (truncated only by the manuscript end).
    """

    __slots__ = ('card_id', 'choices', 'declared_choices', 'text',
                 'occurrences', 'raw', 'pinned_span', '_constraints')

    def __init__(self, card_id, choices=None, text=None, occurrences=None,
                 raw=None, pinned_span=None):
        self.card_id = card_id
        self.text = text
        if text is not None:
            self.declared_choices = [_as_text(text)]
        else:
            self.declared_choices = [_as_text(item) for item in (choices or [])]
        self.choices = list(self.declared_choices)
        self.occurrences = list(occurrences or [])
        self.raw = raw
        self.pinned_span = pinned_span
        self._constraints = []

    def as_dict(self):
        return {
            'card': self.card_id,
            'choices': list(self.declared_choices),
            'occurrences': [occ.as_dict() for occ in self.occurrences],
        }


def _normalise_occurrence(raw, card_id=None, tickets=None):
    if isinstance(raw, CardOccurrence):
        return raw
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        start, end = int(raw[0]), int(raw[1])
        kind = _normalise_kind(raw[2]) if len(raw) >= 3 and isinstance(raw[2], string_types) else None
        value = raw[3] if len(raw) >= 4 else None
        return CardOccurrence(kind=kind, start=start, end=end, value=value, raw=raw)
    if not isinstance(raw, Mapping):
        raise ValueError('cannot interpret card occurrence: {0!r}'.format(raw))
    kind = _first(raw, ('ticket', 'kind', 'type', 'encoding'))
    span = _source_span(raw)
    start = None if span is None else span[0]
    end = None if span is None else span[1]
    ticket = _first(raw, ('ticket_name', 'name', 'label'))
    if ticket is None:
        ticket = kind if kind in TICKET_KINDS else None
    value = _first(raw, ('value', 'expected', 'text', 'word'))
    index = _first(raw, ('index', 'word_index'))
    if kind in TICKET_KINDS:
        kind = _normalise_kind(kind)
    else:
        kind = None
    return CardOccurrence(kind=kind, index=index, start=start, end=end,
                          value=_as_text(value), ticket=ticket,
                          label=_first(raw, ('label', 'ticket_name', 'copy')),
                          raw=raw)


def _infer_card_occurrences(card_id, cards_raw, tickets):
    occurrences = []
    for ticket in tickets:
        if ticket is None:
            continue
        for index, word in enumerate(ticket.words):
            if word.card != card_id:
                continue
            start = word.card_start if word.card_start is not None else word.start
            end = word.card_end if word.card_end is not None else word.end
            occurrences.append(CardOccurrence(kind=ticket.kind, index=index,
                                              start=start, end=end,
                                              value=word.value,
                                              ticket=ticket.name,
                                              label=word.label))
    if not occurrences:
        # A card mapping may use the card id itself as the location key.
        spans = _first(cards_raw, ('spans', 'occurrences', 'places', 'positions'))
        if spans:
            for item in spans:
                occurrences.append(_normalise_occurrence(item, card_id))
    return occurrences


def _occurrence_matches(occurrence, choice):
    kind = occurrence.kind or ALPHABET
    value = occurrence.value
    if value is None:
        return True
    converted = _conversion(kind, choice)
    if kind == JULIUS:
        return julius_tokens(value) == julius_tokens(converted)
    return value == converted


def _filtered_card_choices(card):
    choices = []
    for choice in card.choices:
        if all(_occurrence_matches(occ, choice) for occ in card.occurrences):
            choices.append(choice)
    return choices


def _normalise_cards(cards, tickets):
    if cards is None:
        return []
    result = []
    if isinstance(cards, Mapping):
        iterable = []
        mapping_of_cards = True
        for key, value in cards.items():
            if isinstance(value, Mapping):
                item = dict(value)
                item.setdefault('card', key)
                if _is_index(key):
                    item.setdefault('index', key)
                iterable.append(item)
            else:
                iterable.append({'card': key, 'text': value})
    elif isinstance(cards, (list, tuple)):
        iterable = list(cards)
        mapping_of_cards = False
    else:
        raise ValueError('cannot interpret cards: {0!r}'.format(cards))

    for position, raw in enumerate(iterable):
        if isinstance(raw, WordCard):
            result.append(raw)
            continue
        if not isinstance(raw, Mapping):
            raise ValueError('cannot interpret card: {0!r}'.format(raw))
        card_id = _first(raw, ('card', 'card_id', 'id', 'name', 'label'))
        if card_id is None:
            card_id = 'card-{0}'.format(position)
        text = _first(raw, ('text', 'value', 'fixed', 'kana', 'spelling'))
        if text is not None:
            text = _as_text(text)
        if text is not None and _first(raw, (
                'choices', 'candidates', 'allowed', 'alternatives',
                'spellings', 'options')) is not None:
            text = None
        choices_raw = _first(raw, ('choices', 'candidates', 'allowed',
                                   'alternatives', 'spellings', 'options'))
        if choices_raw is None and text is None:
            choices = []
        elif isinstance(choices_raw, string_types):
            choices = [_as_text(choices_raw)]
        elif choices_raw is None:
            choices = []
        else:
            choices = [_as_text(item) for item in choices_raw]
        occurrences_raw = _first(raw, ('occurrences', 'uses', 'places',
                                       'references', 'spans'))
        occurrences = []
        if occurrences_raw:
            if isinstance(occurrences_raw, Mapping):
                if mapping_of_cards and _is_index(card_id) and card_id in occurrences_raw:
                    occurrences_raw = occurrences_raw[card_id]
                else:
                    occurrences_raw = [{'ticket': key, 'value': value}
                                       for key, value in occurrences_raw.items()]
            for item in occurrences_raw:
                occurrences.append(_normalise_occurrence(item, card_id, tickets))
        if not occurrences:
            occurrences.extend(_infer_card_occurrences(card_id, raw, tickets))
        pinned = _first(raw, ('pinned_span', 'span', 'source_span',
                              'fixed_span', 'card_span'))
        if isinstance(pinned, (list, tuple)) and len(pinned) >= 2:
            pinned = (int(pinned[0]), int(pinned[1]))
        elif not isinstance(pinned, tuple):
            pinned = None
        if occurrences and all(occ.start is not None for occ in occurrences):
            first_start = occurrences[0].start
            if all(occ.start == first_start for occ in occurrences
                   if occ.start is not None):
                ends = set(occ.end for occ in occurrences if occ.end is not None)
                if len(ends) == 1:
                    pinned = (first_start, ends.pop())
        card = WordCard(card_id, choices=choices, text=text,
                        occurrences=occurrences, raw=raw, pinned_span=pinned)
        card.choices = _filtered_card_choices(card)
        card._constraints = [(occ.start, occ.end, card.card_id)
                             for occ in occurrences
                             if occ.start is not None and occ.end is not None]
        result.append(card)
    return result


# ---------------------------------------------------------------------------
# solver
# ---------------------------------------------------------------------------

class _Node(object):
    __slots__ = ('start', 'end', 'text', 'alphabet', 'julius', 'tokens',
                 'source', 'previous')

    def __init__(self, start, end, text, alphabet, julius, tokens,
                 previous=None, source=None):
        self.start = start
        self.end = end
        self.text = text
        self.alphabet = alphabet
        self.julius = julius
        self.tokens = tokens
        self.source = source or {}
        self.previous = previous


class _Solution(object):
    __slots__ = ('manuscript', 'node', 'card_choices', '_boundaries')

    def __init__(self, manuscript, node, card_choices=None):
        self.manuscript = manuscript
        self.node = node
        self.card_choices = dict(card_choices or {})
        self._boundaries = None

    @property
    def boundaries(self):
        if self._boundaries is None:
            words = self.words()
            self._boundaries = tuple(word.end for word in words[:-1])
        return self._boundaries

    def words(self):
        chain = []
        node = self.node
        while node is not None:
            chain.append(node)
            node = node.previous
        chain.reverse()
        return chain

    def word_records(self):
        result = []
        for index, node in enumerate(self.words()):
            result.append({
                'index': index,
                'start': node.start,
                'end': node.end,
                'text': node.text,
                'alphabet': node.alphabet,
                'julius': node.julius,
                'tokens': julius_token_count(node.julius),
                'julius_tokens': julius_tokens(node.julius),
                'source': node.source,
            })
        return result

    def signature(self):
        return (self.manuscript, self.boundaries,
                tuple(sorted(self.card_choices.items())))

    def as_dict(self):
        return {
            'manuscript': self.manuscript,
            'boundaries': list(self.boundaries),
            'words': self.word_records(),
            'cards': {key: value for key, value in self.card_choices.items()},
        }


def _token_compare(kind, expected, actual):
    if kind == JULIUS:
        return julius_tokens(expected) == julius_tokens(actual)
    return expected == actual


def _check_observation(obs, kind, start, end, converted, cursor):
    """Return (ok, next_cursor, reason, detail)."""
    if obs.start is not None and obs.start != start:
        return False, cursor, 'span_start', (obs.start, start)
    if obs.end is not None and obs.end != end:
        return False, cursor, 'span_end', (obs.end, end)
    if obs.value is not None:
        if not _token_compare(kind, obs.value, converted):
            return False, cursor, 'value', (obs.value, converted)
    next_cursor = cursor
    if kind == JULIUS:
        count = julius_token_count(converted)
    else:
        count = len(converted)
    if obs.token_start is not None:
        if obs.token_start != cursor and obs.token_start != cursor + 1:
            return False, cursor, 'token_start', (obs.token_start, cursor)
    if obs.token_end is not None:
        expected_end = obs.token_end
        if expected_end != cursor + count and expected_end != cursor + count + 1:
            return False, cursor, 'token_end', (expected_end, cursor + count)
    if obs.token_count is not None and obs.token_count != count:
        return False, cursor, 'token_count', (obs.token_count, count)
    next_cursor = cursor + count
    return True, next_cursor, None, None


def _allowed_positions(boundaries, length):
    values = [pos for pos in boundaries if 0 < pos < length]
    return tuple(sorted(set(values)))


def _card_constraints(card_choices, cards, manuscript_length=None):
    """Return [(start, end, text, card_id)] for selected card choices."""
    constraints = []
    for card in cards:
        choice = card_choices.get(card.card_id)
        if choice is None:
            continue
        for occurrence in card.occurrences:
            if occurrence.start is None:
                continue
            start = occurrence.start
            if occurrence.end is not None:
                end = occurrence.end
            elif card.pinned_span is not None:
                pinned_start, pinned_end = card.pinned_span
                if start == pinned_start:
                    end = pinned_end
                else:
                    end = start + (pinned_end - pinned_start)
            else:
                end = start + len(choice)
            if manuscript_length is not None:
                end = min(end, manuscript_length)
            if end <= start:
                continue
            constraints.append((start, end, choice, card.card_id))
    constraints.sort()
    return constraints


def _constraint_ok(constraints, start, end, text):
    for card_start, card_end, choice, card_id in constraints:
        if card_start >= end:
            continue
        if card_end <= start:
            continue
        if card_start < start or card_end > end:
            return False
        if text[card_start - start:card_end - start] != choice:
            return False
    return True


def _whole_ok(kind, whole, solution):
    if whole is None:
        return True
    words = solution.words()
    if kind == ALPHABET:
        return ''.join(node.alphabet for node in words) == whole
    tokens = []
    for node in words:
        tokens.extend(julius_tokens(node.julius))
    return tokens == julius_tokens(whole)


def _whole_text(kind, whole, solution):
    if whole is None:
        return None
    words = solution.words()
    if kind == ALPHABET:
        return ''.join(node.alphabet for node in words)
    parts = [node.julius for node in words if node.julius]
    return '  '.join(parts)


class _Solver(object):
    """Depth-first segmentation search for one manuscript candidate."""

    def __init__(self, manuscript, boundaries, alphabet, julius, cards,
                 cache, max_solutions=2):
        self.manuscript = manuscript
        self.length = len(manuscript)
        self.boundaries = _allowed_positions(boundaries, self.length)
        self.alphabet = alphabet
        self.julius = julius
        self.cards = cards
        self.cache = cache
        self.max_solutions = max_solutions
        self.solutions = []
        self.failures = []
        self.card_choices = {}
        self.constraints = []
        self._solution_seen = set()
        self._choice_iter = None

    def _convert(self, kind, text):
        return self.cache.convert(kind, text)

    def _obs_at(self, ticket, index):
        if ticket is None or index >= len(ticket.words):
            return None
        return ticket.words[index]

    def solve(self, word_count=None):
        if word_count is None:
            if self.alphabet is not None and self.alphabet.words:
                word_count = len(self.alphabet.words)
            elif self.julius is not None and self.julius.words:
                word_count = len(self.julius.words)
        if word_count is not None:
            self._solve_fixed(word_count)
        else:
            self._solve_free()
        return self.solutions

    def _solve_fixed(self, word_count):
        self.word_count = word_count
        if word_count <= 0:
            if self.length == 0:
                for choice_map in self._card_choice_maps():
                    self.card_choices = choice_map
                    self.constraints = _card_constraints(
                        choice_map, self.cards, self.length)
                    self._finish(0, None)
            return
        # Only try candidate card spellings that the card's direct
        # observations leave open.  Known choices are converted once and
        # reused for every card occurrence and every candidate manuscript.
        choice_map, complete = self._next_card_choice_map()
        while complete:
            self.card_choices = choice_map
            self.constraints = _card_constraints(choice_map, self.cards,
                                                 self.length)
            self._state_seen = set()
            self._dfs_iterative()
            if len(self.solutions) >= self.max_solutions:
                break
            choice_map, complete = self._next_card_choice_map()

    def _card_choice_maps(self):
        maps = [{}]
        for card in self.cards:
            choices = card.choices
            if not choices:
                continue
            expanded = []
            for base in maps:
                for choice in choices:
                    item = dict(base)
                    item[card.card_id] = choice
                    expanded.append(item)
            maps = expanded
            if len(maps) > MAX_CARD_COMBINATIONS:
                break
        return maps

    def _next_card_choice_map(self):
        """Yield one open card spelling combination per call."""
        if self._choice_iter is None:
            self._choice_iter = iter(self._card_choice_maps())
        try:
            return next(self._choice_iter), True
        except StopIteration:
            self._choice_iter = None
            return {}, False

    def _valid_word(self, start, end, word_index, alphabet_cursor,
                    julius_cursor):
        text = self.manuscript[start:end]
        if not _constraint_ok(self.constraints, start, end, text):
            return None
        converted_a = self._convert(ALPHABET, text)
        converted_j = self._convert(JULIUS, text)
        obs_a = self._obs_at(self.alphabet, word_index)
        obs_j = self._obs_at(self.julius, word_index)
        next_a = alphabet_cursor
        next_j = julius_cursor
        if obs_a is not None:
            ok, next_a, reason, detail = _check_observation(
                obs_a, ALPHABET, start, end, converted_a, alphabet_cursor)
            if not ok:
                self._record_failure(ALPHABET, word_index, start, end,
                                    obs_a, reason, detail)
                return None
        if obs_j is not None:
            ok, next_j, reason, detail = _check_observation(
                obs_j, JULIUS, start, end, converted_j, julius_cursor)
            if not ok:
                self._record_failure(JULIUS, word_index, start, end,
                                    obs_j, reason, detail)
                return None
        tokens = tuple(julius_tokens(converted_j))
        source = {
            'alphabet_index': word_index if obs_a is not None else None,
            'julius_index': word_index if obs_j is not None else None,
        }
        card_ids = sorted(set(
            card_id for card_start, card_end, choice, card_id in self.constraints
            if card_start < end and card_end > start))
        if card_ids:
            source['cards'] = card_ids
        return (text, converted_a, converted_j, tokens, next_a, next_j, source)

    def _record_failure(self, kind, word_index, start, end, obs, reason, detail):
        if len(self.failures) >= 64:
            return
        if reason == 'token_start':
            expected = obs.token_start
            actual = detail[1]
        elif reason == 'token_end':
            expected = obs.token_end
            actual = detail[1]
        elif reason in ('token_count', 'value'):
            expected = detail[0]
            actual = detail[1]
        else:
            expected = obs.value
            actual = detail
        self.failures.append({
            'ticket': kind,
            'ticket_word': word_index,
            'source_span': [start, end],
            'source_text': self.manuscript[start:end],
            'observed_span': obs.span,
            'reason': reason,
            'expected': expected,
            'actual': actual,
        })

    def _candidate_ends(self, start, word_index, remaining):
        obs_a = self._obs_at(self.alphabet, word_index)
        obs_j = self._obs_at(self.julius, word_index)
        fixed = []
        for obs in (obs_a, obs_j):
            if obs is not None and obs.end is not None:
                fixed.append(obs.end)
            elif obs is not None and obs.start is not None and start != obs.start:
                return []
        if fixed:
            if len(set(fixed)) != 1:
                return []
            end = fixed[0]
            if end <= start:
                return []
            return [end]
        max_end = self.length - remaining
        candidates = [pos for pos in self.boundaries if start < pos <= max_end]
        if remaining == 0:
            candidates.append(self.length)
        return sorted(set(candidates))

    def _dfs_iterative(self):
        """Iterative depth-first search, safe for very long manuscripts."""
        stack = [(0, 0, 0, 0, None)]
        while stack:
            if len(self.solutions) >= self.max_solutions:
                return
            start, word_index, alphabet_cursor, julius_cursor, parent = stack.pop()
            if word_index == self.word_count:
                if start == self.length:
                    self._finish(alphabet_cursor, parent)
                continue
            remaining = self.word_count - word_index - 1
            children = []
            for end in self._candidate_ends(start, word_index, remaining):
                state_key = (start, end, word_index, alphabet_cursor,
                             julius_cursor)
                if state_key in self._state_seen:
                    continue
                self._state_seen.add(state_key)
                result = self._valid_word(start, end, word_index,
                                          alphabet_cursor, julius_cursor)
                if result is None:
                    continue
                (text, converted_a, converted_j, tokens, next_a, next_j,
                 source) = result
                node = _Node(start, end, text, converted_a, converted_j,
                             tokens, parent, source)
                children.append((end, word_index + 1, next_a, next_j, node))
            for child in reversed(children):
                stack.append(child)

    def _finish(self, cursor, node):
        solution = _Solution(self.manuscript, node, self.card_choices)
        if not _whole_ok(ALPHABET, self.alphabet.whole if self.alphabet else None,
                         solution):
            self._record_whole_failure(ALPHABET, solution)
            return
        if not _whole_ok(JULIUS, self.julius.whole if self.julius else None,
                         solution):
            self._record_whole_failure(JULIUS, solution)
            return
        for kind, ticket in ((ALPHABET, self.alphabet),
                             (JULIUS, self.julius)):
            if ticket is None or ticket.token_count is None:
                continue
            count = sum(len(word.alphabet) if kind == ALPHABET
                        else len(word.tokens) for word in solution.words())
            if count != ticket.token_count:
                if len(self.failures) < 64:
                    self.failures.append({
                        'ticket': kind,
                        'ticket_word': None,
                        'source_span': [0, self.length],
                        'source_text': self.manuscript,
                        'observed_span': None,
                        'reason': 'token_count',
                        'expected': ticket.token_count,
                        'actual': count,
                    })
                return
        signature = solution.signature()
        if signature in self._solution_seen:
            return
        self._solution_seen.add(signature)
        self.solutions.append(solution)
        # ``max_solutions`` means the number of *differing* explanations
        # that must be shown; duplicate signatures above do not count.

    def _record_whole_failure(self, kind, solution):
        ticket = self.alphabet if kind == ALPHABET else self.julius
        if ticket is None or ticket.whole is None:
            return
        if len(self.failures) >= 64:
            return
        words = solution.words()
        actual = _whole_text(kind, ticket.whole, solution)
        self.failures.append({
            'ticket': kind,
            'ticket_word': None,
            'source_span': [0, self.length],
            'source_text': self.manuscript,
            'observed_span': None,
            'reason': 'whole',
            'expected': ticket.whole,
            'actual': actual,
        })

    def _solve_free(self):
        """Enumerate explanations when no ticket lists per-word cells.

        The free path enumerates all segmentations permitted by the gaps,
        but stops as soon as two complete explanations are found.  A whole
        value on either ticket is checked against the joined word values.
        """
        self.word_count = None
        self._solution_seen = set()
        span_starts = set()
        span_ends = set()
        for ticket in (self.alphabet, self.julius):
            if ticket is None:
                continue
            for word in ticket.words:
                if word.start is not None:
                    span_starts.add(word.start)
                if word.end is not None:
                    span_ends.add(word.end)
        final = self.length
        if span_starts or span_ends:
            if not span_ends:
                return
            final = max(span_ends)
            start_limit = min(span_starts) if span_starts else 0
            ends = [pos for pos in self.boundaries if pos <= final]
            ends = [pos for pos in ends if pos >= start_limit or pos == final]
        else:
            ends = list(self.boundaries)
        ends = sorted(set(ends) | {final})
        ends = [pos for pos in ends if 0 < pos <= final]

        for choice_map in self._card_choice_maps():
            self.card_choices = choice_map
            self.constraints = _card_constraints(choice_map, self.cards,
                                                 self.length)
            if self._free_dfs(0, 0, None, ends, final):
                return

    def _free_dfs(self, start, cursor, parent, ends, final):
        if start == final:
            self._finish(cursor, parent)
            return len(self.solutions) >= self.max_solutions
        for end in ends:
            if end <= start:
                continue
            result = self._free_word(start, end, parent, 0)
            if result is None:
                continue
            tokens = julius_token_count(result.julius)
            if end == final:
                self._finish(cursor + tokens, result)
                if len(self.solutions) >= self.max_solutions:
                    return True
                continue
            if self._free_dfs(end, cursor + tokens, result, ends, final):
                return True
        return False

    def _free_word(self, start, end, parent, index):
        text = self.manuscript[start:end]
        if not _constraint_ok(self.constraints, start, end, text):
            return None
        converted_a = self._convert(ALPHABET, text)
        converted_j = self._convert(JULIUS, text)
        obs_a = self._obs_at(self.alphabet, index)
        obs_j = self._obs_at(self.julius, index)
        if obs_a is not None:
            ok, _, reason, detail = _check_observation(
                obs_a, ALPHABET, start, end, converted_a, 0)
            if not ok:
                self._record_failure(ALPHABET, index, start, end, obs_a,
                                     reason, detail)
                return None
        if obs_j is not None:
            ok, _, reason, detail = _check_observation(
                obs_j, JULIUS, start, end, converted_j, 0)
            if not ok:
                self._record_failure(JULIUS, index, start, end, obs_j,
                                     reason, detail)
                return None
        return _Node(start, end, text, converted_a, converted_j,
                     tuple(julius_tokens(converted_j)), parent)



# ---------------------------------------------------------------------------
# result object
# ---------------------------------------------------------------------------

class Reconciliation(dict):
    """Dictionary result with attribute access for the usual keys."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)

    def __setattr__(self, name, value):
        self[name] = value

    def __repr__(self):  # pragma: no cover - debugging aid
        return 'Reconciliation(status={0!r}, solutions={1})'.format(
            self.get('status'), len(self.get('solutions', ())))

    @property
    def ok(self):
        return self.get('status') != 'incompatible'

    @property
    def confirmed(self):
        return self.get('confirmed', [])

    @property
    def segmentations(self):
        return self.get('solutions', [])



# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------

def _solution_summary(solution, preferred=None):
    words = solution.word_records()
    boundaries = [record['end'] for record in words[:-1]]
    summary = {
        'manuscript': solution.manuscript,
        'boundaries': boundaries,
        'word_boundaries': boundaries + [len(solution.manuscript)],
        'words': words,
        'cards': dict(solution.card_choices),
    }
    if preferred is not None:
        summary['known'] = preferred
    return summary


def _confirmed_part(solutions):
    """Source positions and boundaries shared by every explanation."""
    if not solutions:
        return []
    prefix_limit = _common_prefix_length(solutions)
    first = solutions[0]
    others = [solution.word_records() for solution in solutions[1:]]
    common = []
    common_boundaries = []
    for record in first.word_records():
        if record['end'] > prefix_limit:
            break
        if all(_record_at_batch(records, record) for records in others):
            common.append(record)
            if record['end'] < len(first.manuscript):
                common_boundaries.append(record['end'])
    ends = set(common_boundaries)
    result = []
    for record in common:
        text = first.manuscript[record['start']:record['end']]
        result.append({
            'start': record['start'],
            'end': record['end'],
            'text': text,
            'alphabet': record['alphabet'],
            'julius': record['julius'],
            'tokens': record['tokens'],
            'boundary_after': record['end'] in ends,
        })
    return result


def _record_at_batch(records, record):
    for item in records:
        if item['start'] == record['start']:
            return item['end'] == record['end'] and item['text'] == record['text']
    return False


def _confirmed_prefix(solutions):
    if not solutions:
        return None
    prefix = _common_prefix_length(solutions)
    if prefix <= 0:
        return None
    text = solutions[0].manuscript[:prefix]
    boundaries = set(solutions[0].boundaries)
    # Only a boundary agreed by every explanation is confirmed.
    for solution in solutions[1:]:
        boundaries &= set(solution.boundaries)
    split = max([pos for pos in boundaries if pos <= prefix] or [prefix])
    first_text = solutions[0].manuscript[:split]
    rest_text = solutions[0].manuscript[split:prefix]
    return {
        'start': 0,
        'end': prefix,
        'text': text,
        'boundary_after': split if split < prefix else None,
        'alphabet': (kana2alphabet(first_text) +
                     kana2alphabet(rest_text)),
        'julius': hiragana2julius(first_text) + (
            ' ' + hiragana2julius(rest_text) if rest_text else ''),
    }


def _common_prefix_length(solutions):
    """Common spelled prefix of the candidate manuscripts themselves."""
    if not solutions:
        return 0
    manuscripts = [solution.manuscript for solution in solutions]
    limit = min(len(text) for text in manuscripts)
    for i in range(limit):
        chars = set(text[i] for text in manuscripts)
        if len(chars) > 1:
            return i
    return limit


def _card_conflict(cards, solutions):
    """Report cards whose occurrences cannot share one spelling.

    A card conflict arises when two direct whole-word tickets pin different
    admissible spellings of the same physical card.  It is kept separate from
    a ticket incompatibility because each ticket alone may still be valid.
    """
    conflicts = []
    for card in cards:
        if not card.declared_choices:
            continue
        constraints = []
        for occurrence in card.occurrences:
            if occurrence.value is None:
                continue
            matching = tuple(sorted(
                choice for choice in card.declared_choices
                if _occurrence_matches(occurrence, choice)))
            if not matching:
                conflicts.append({
                    'card': card.card_id,
                    'reason': 'unrecordable',
                    'value': occurrence.value,
                    'recorded_by': {
                        'ticket': occurrence.kind or ALPHABET,
                        'ticket_name': occurrence.ticket,
                        'span': occurrence.span,
                    },
                    'choices': list(card.declared_choices),
                })
                continue
            constraints.append((matching, occurrence))
        allowed = list(card.declared_choices)
        narrowed_by = None
        for matching, occurrence in constraints:
            new_allowed = [choice for choice in allowed if choice in matching]
            if not new_allowed:
                if narrowed_by is not None:
                    first_set, first_occ = narrowed_by
                    conflicts.append({
                        'card': card.card_id,
                        'reason': 'conflict',
                        'choices': list(card.declared_choices),
                        'tickets': [
                            {
                                'ticket': first_occ.kind or ALPHABET,
                                'card': card.card_id,
                                'choice': first_set[0],
                                'span': first_occ.span,
                                'value': first_occ.value,
                                'ticket_name': (first_occ.label or
                                                first_occ.ticket),
                            },
                            {
                                'ticket': occurrence.kind or ALPHABET,
                                'card': card.card_id,
                                'choice': matching[0],
                                'span': occurrence.span,
                                'value': occurrence.value,
                                'ticket_name': (occurrence.label or
                                                occurrence.ticket),
                            },
                        ],
                    })
                break
            if len(new_allowed) < len(allowed):
                narrowed_by = (new_allowed, occurrence)
            allowed = new_allowed
    return conflicts


def _diagnostics(solutions, failures, cards):
    result = {
        'confirmed': _confirmed_part(solutions),
        'ambiguous_positions': [],
        'failures': failures[:16],
    }
    if solutions:
        if len(solutions) > 1:
            boundary_positions = sorted(
                set(pos for solution in solutions
                    for pos in solution.boundaries))

            for pos in boundary_positions:
                in_all = all(pos in solution.boundaries
                             for solution in solutions)
                in_none = all(pos not in solution.boundaries
                              for solution in solutions)
                if in_all or in_none:
                    continue
                result['ambiguous_positions'].append({
                    'position': pos,
                    'boundary_in_some': True,
                    'boundary_in_others': False,
                })
        prefix = _common_prefix_length(solutions)
        if prefix < min(len(solution.manuscript) for solution in solutions):
            result['divergent_position'] = prefix
        if len(solutions) > 1:
            ambiguous = [entry for entry in result['ambiguous_positions']
                         if entry['position'] <= prefix]
            if ambiguous:
                result['boundary_divergence'] = ambiguous
            else:
                prefix_record = _confirmed_prefix(solutions)
                if prefix_record is not None:
                    result['confirmed_prefix'] = prefix_record
    conflicts = _card_conflict(cards, solutions)
    if conflicts:
        result['card_conflicts'] = conflicts
    return result


def _forced_card_search(solver, cards):
    """Report cards whose admissible choices were narrowed to nothing."""
    return _card_conflict(cards, [])


def _run(manuscript, boundaries, alphabet_ticket, julius_ticket, cards,
         max_solutions=2, cache=None):
    cache = cache if cache is not None else ConversionCache()
    manuscripts = _normalise_manuscript(manuscript)
    parsed_alphabet = _normalise_ticket(alphabet_ticket, ALPHABET, 'alphabet')
    parsed_julius = _normalise_ticket(julius_ticket, JULIUS, 'julius')
    normalised_cards = _normalise_cards(cards, [parsed_alphabet, parsed_julius])

    observations = []
    word_counts = []
    for ticket in (parsed_alphabet, parsed_julius):
        if ticket is not None and ticket.words:
            observations.extend(ticket.words)
            word_counts.append(len(ticket.words))
    all_solutions = []
    all_failures = []
    per_candidate = []
    if len(set(word_counts)) > 1:
        for text in manuscripts:
            per_candidate.append({
                'manuscript': text,
                'solution_count': 0,
                'failures': [{
                    'ticket': 'word_count',
                    'ticket_word': None,
                    'source_span': [0, len(text)],
                    'source_text': text,
                    'observed_span': None,
                    'reason': 'word_count',
                    'expected': word_counts[0],
                    'actual': word_counts[1],
                }],
            })
        all_failures = [{
            'ticket': 'word_count',
            'ticket_word': None,
            'source_span': [0, len(manuscripts[0])],
            'source_text': manuscripts[0],
            'observed_span': None,
            'reason': 'word_count',
            'expected': word_counts[0],
            'actual': word_counts[1],
        }]
        return _assemble(all_solutions, all_failures, normalised_cards,
                         per_candidate)

    unsatisfiable = [card for card in normalised_cards
                     if card.declared_choices and not card.choices]
    usable_cards = [card for card in normalised_cards
                    if not (card.declared_choices and not card.choices)]
    for text in manuscripts:
        span_positions = set()
        for observation in observations:
            if observation.start is not None:
                span_positions.add(int(observation.start))
            if observation.end is not None:
                span_positions.add(int(observation.end))
        if boundaries is None and span_positions:
            allowed = sorted(set(range(1, len(text))) | span_positions)
        else:
            allowed = _normalise_boundaries(boundaries, len(text))
        allowed = [pos for pos in allowed if 0 < pos < len(text)]
        if unsatisfiable:
            forced = _forced_card_search(None, unsatisfiable)
            per_candidate.append({
                'manuscript': text,
                'solution_count': 0,
                'failures': [],
                'forced_card_solutions': forced,
            })
            for conflict in forced:
                all_failures.append({
                    'ticket': 'card',
                    'ticket_word': None,
                    'source_span': [0, len(text)],
                    'source_text': text,
                    'observed_span': None,
                    'reason': 'card_conflict',
                    'expected': conflict.get('choices'),
                    'actual': conflict.get('tickets'),
                    'card': conflict.get('card'),
                })
            continue
        solver = _Solver(text, allowed, parsed_alphabet, parsed_julius,
                         usable_cards, cache, max_solutions)
        if solver.solve():
            per_candidate.append({
                'manuscript': text,
                'solution_count': len(solver.solutions),
                'failures': [],
            })
            all_solutions.extend(solver.solutions)
            continue
        # Try a card spelling that none of the direct observations pinned.
        # This distinguishes a genuinely contradictory card from a book that
        # simply has no admissible cards.
        forced = _forced_card_search(solver, usable_cards)
        per_candidate.append({
            'manuscript': text,
            'solution_count': 0,
            'failures': solver.failures[:8],
            'forced_card_solutions': forced,
        })
        if forced:
            for conflict in forced:
                all_failures.append({
                    'ticket': 'card',
                    'ticket_word': None,
                    'source_span': [0, len(text)],
                    'source_text': text,
                    'observed_span': None,
                    'reason': 'card_conflict',
                    'expected': conflict.get('choices'),
                    'actual': conflict.get('tickets'),
                    'card': conflict.get('card'),
                })
        if not all_failures:
            all_failures = solver.failures
    if not all_failures:
        for candidate in per_candidate:
            if candidate.get('failures'):
                all_failures = list(candidate['failures'])
                break

    result = _assemble(all_solutions, all_failures, normalised_cards,
                       per_candidate)
    return result


def _assemble(all_solutions, all_failures, normalised_cards, per_candidate):
    if all_solutions:
        status = 'confirmed' if len(all_solutions) == 1 else 'ambiguous'
    else:
        status = 'incompatible'
    result = Reconciliation()
    result['status'] = status
    result['ok'] = status != 'incompatible'
    result['manuscript'] = all_solutions[0].manuscript if all_solutions else None
    result['solutions'] = [_solution_summary(solution) for solution in all_solutions]
    card_conflicts = _card_conflict(normalised_cards, all_solutions)
    result['diagnostics'] = _diagnostics(all_solutions, all_failures,
                                         normalised_cards)
    result['diagnostics']['card_conflicts'] = card_conflicts
    result['card_conflicts'] = card_conflicts
    result['confirmed'] = result['diagnostics']['confirmed']
    if status == 'ambiguous':
        result['ambiguous_positions'] = result['diagnostics'].get(
            'ambiguous_positions', [])
        if 'divergent_position' in result['diagnostics']:
            result['divergent_position'] = result['diagnostics'][
                'divergent_position']
        if 'boundary_divergence' in result['diagnostics']:
            result['boundary_divergence'] = result['diagnostics'][
                'boundary_divergence']
        if 'confirmed_prefix' in result['diagnostics']:
            result['confirmed_prefix'] = result['diagnostics'][
                'confirmed_prefix']
        result['explanation'] = (
            'two complete segmentations reproduce both tickets; a further '
            'ticket is needed to choose')
    elif status == 'confirmed':
        result['explanation'] = 'the registered boundaries are fully determined'
    else:
        result['explanation'] = _incompatible_explanation(all_failures)
        result['failures'] = all_failures[:16]
    result['candidates'] = per_candidate
    return result


def _incompatible_explanation(failures):
    parts = []
    for failure in failures[:4]:
        if failure.get('reason') == 'value':
            parts.append(
                'ticket {0!r} word {1} wants {2!r} but the source span {3!r} '
                'converts to {4!r}'.format(
                    failure['ticket'], failure.get('ticket_word'),
                    failure.get('expected'), failure.get('source_text'),
                    failure.get('actual')))
        elif failure.get('reason') == 'whole':
            parts.append(
                'ticket {0!r} whole value {1!r} cannot be reproduced'.format(
                    failure['ticket'], failure.get('expected')))
        elif failure.get('reason') == 'card_conflict':
            parts.append(
                'physical word card {0!r} is pinned by contradictory tickets '
                '{1!r}'.format(failure.get('card'), failure.get('actual')))
        elif failure.get('reason') == 'word_count':
            parts.append(
                'the two tickets record different word counts ({0!r} vs '
                '{1!r})'.format(failure.get('expected'), failure.get('actual')))
        elif failure.get('reason') == 'token_count':
            parts.append(
                'ticket {0!r} word {1} needs {2!r} tokens from source span '
                '{3!r}, which yields {4!r}'.format(
                    failure['ticket'], failure.get('ticket_word'),
                    failure.get('expected'), failure.get('source_text'),
                    failure.get('actual')))
        elif failure.get('reason') in ('token_start', 'token_end'):
            parts.append(
                'ticket {0!r} word {1} token range cannot be met at source '
                'span {2!r}'.format(failure['ticket'],
                                    failure.get('ticket_word'),
                                    failure.get('source_text')))
        else:
            parts.append(
                'ticket {0!r} word {1} fixes source span {2!r}, which the '
                'other ticket or the allowed gaps do not permit'.format(
                    failure['ticket'], failure.get('ticket_word'),
                    failure.get('observed_span')))
    if not parts:
        return 'no common manuscript and segmentation satisfies both tickets'
    return '; '.join(parts)


def reconcile(manuscript=None, boundaries=None, alphabet=None, julius=None,
              cards=None, max_solutions=2, cache=None, **kwargs):
    """Reconcile a Roman ticket and a Julius ticket on one manuscript.

    Parameters are the approved hiragana manuscript (a string or a sequence
    of spelling candidates), the allowed interior split positions, the two
    tickets, and optional physical word cards.  Tickets accept ranges,
    whole values, token counts, and card references; see the module docstring.

    Returns a :class:`Reconciliation` mapping with ``status`` equal to
    ``'confirmed'``, ``'ambiguous'`` or ``'incompatible'``, the full
    ``solutions``, and ``confirmed`` source positions with their boundaries.
    """
    manuscript_kw, boundaries_kw, alphabet_kw, julius_kw, tickets_kw, cards_kw, options = _normalise_kwargs(kwargs)
    if manuscript_kw is not None:
        manuscript = manuscript_kw
    if boundaries_kw is not None:
        boundaries = boundaries_kw
    if alphabet_kw is not None:
        alphabet = alphabet_kw
    if julius_kw is not None:
        julius = julius_kw
    if cards_kw is not None:
        cards = cards_kw
    if tickets_kw is not None:
        pair_alphabet, pair_julius = _split_tickets(tickets_kw)
        if alphabet is None:
            alphabet = pair_alphabet
        if julius is None:
            julius = pair_julius
    if alphabet is None and julius is None:
        raise ValueError('at least one ticket is required')
    if max_solutions is None:
        max_solutions = options.get('max_solutions', 2)
    if cache is None:
        cache = options.get('cache')
    return _run(manuscript, boundaries, alphabet, julius, cards,
                max_solutions=max_solutions, cache=cache)


def reconcile_tickets(tickets=None, manuscript=None, boundaries=None, cards=None,
                      max_solutions=2, cache=None, **kwargs):
    """Same as :func:`reconcile` with the two tickets given together."""
    manuscript_kw, boundaries_kw, alphabet_kw, julius_kw, tickets_kw, cards_kw, options = _normalise_kwargs(kwargs)
    if manuscript_kw is not None:
        manuscript = manuscript_kw
    if boundaries_kw is not None:
        boundaries = boundaries_kw
    if cards_kw is not None:
        cards = cards_kw
    if tickets_kw is not None and tickets is None:
        tickets = tickets_kw
    alphabet, julius = _split_tickets(tickets)
    if alphabet is None and alphabet_kw is not None:
        alphabet = alphabet_kw
    if julius is None and julius_kw is not None:
        julius = julius_kw
    if alphabet is None and julius is None:
        raise ValueError('at least one ticket is required')
    return _run(manuscript, boundaries, alphabet, julius, cards,
                max_solutions=max_solutions, cache=cache)


def reconcile_kana_tickets(manuscript, boundaries=None, tickets=None,
                           **kwargs):
    """Seed alias for :func:`reconcile`."""
    return reconcile(manuscript, boundaries=boundaries, tickets=tickets,
                     **kwargs)


def reconcile_transliteration(*args, **kwargs):
    """Seed alias for :func:`reconcile`."""
    if len(args) >= 2 and 'tickets' not in kwargs and 'alphabet' not in kwargs:
        manuscript, tickets = args[0], args[1]
        rest = args[2:]
        if rest:
            return reconcile(manuscript, boundaries=rest[0], tickets=tickets,
                             **kwargs)
        return reconcile(manuscript, tickets=tickets, **kwargs)
    return reconcile(*args, **kwargs)


class Reconciler(object):
    """Reusable reconciler for repeated checks of an edited manuscript.

    The bounded conversion cache survives across calls, so a batch with
    repeated words converts each distinct word once.  When a manuscript is
    re-submitted after a small damage patch that touches one already fixed
    word span, only that word is reconverted and spliced into the previous
    confirmed explanation; whole-value tickets are rechecked from the new
    manuscript.  Any structural change falls back to a full search.
    """

    def __init__(self, max_cache_bytes=DEFAULT_CACHE_BYTES, max_solutions=2):
        self.cache = ConversionCache(max_cache_bytes)
        self.max_solutions = max_solutions
        self.last = None
        self._last_key = None
        self._last_solution = None
        self._last_spans = None
        self.incremental_hits = 0
        self.incremental_fallbacks = 0

    def check(self, manuscript, boundaries=None, **kwargs):
        key = _call_key(manuscript, boundaries, kwargs)
        spans = None
        if (self._last_solution is not None and self.last is not None
                and self.last.get('status') == 'confirmed'
                and key['cards'] is None
                and not _has_card_reference(key['alphabet'])
                and not _has_card_reference(key['julius'])
                and _same_shape(key, self._last_key)):
            spans = _ticket_spans(key['alphabet'], key['julius'])
            if (spans[0] is not None and spans[1] is not None
                    and spans == self._last_spans):
                fast = self._incremental(key, spans)
                if fast is not None:
                    self.incremental_hits += 1
                    self.last = fast
                    self._last_key = key
                    self._last_spans = spans
                    return fast
        self.incremental_fallbacks += 1
        result = reconcile(manuscript, boundaries=boundaries,
                           max_solutions=self.max_solutions,
                           cache=self.cache, **kwargs)
        self.last = result
        self._last_key = key
        self._last_spans = spans or _ticket_spans(key['alphabet'],
                                                  key['julius'])
        self._last_solution = (result['solutions'][0]
                               if result.get('solutions') else None)
        return result

    reconcile = check

    def _incremental(self, key, spans):
        previous = self._last_solution
        previous_words = previous.get('words') or []
        new_manuscript = key['manuscript']
        old_manuscript = self._last_key['manuscript']
        if len(new_manuscript) != len(old_manuscript):
            return None
        if new_manuscript == old_manuscript:
            return None
        if (tuple(key['candidates'][1:]) !=
                tuple(self._last_key['candidates'][1:])):
            return None
        spans_a, spans_j = spans
        if spans_a != spans_j or len(spans_a) != len(previous_words):
            return None
        first_change = _first_diff(old_manuscript, new_manuscript)
        last_change = _last_diff(old_manuscript, new_manuscript)
        if first_change is None:
            return None
        ends = [end for start, end in spans_a]
        index = bisect_right(ends, first_change)
        if index >= len(spans_a):
            return None
        start, end = spans_a[index]
        if start > first_change or end <= last_change:
            return None
        if (previous_words[index]['start'],
                previous_words[index]['end']) != (start, end):
            return None
        if not _other_observations_unchanged(key['alphabet'], ALPHABET,
                                             previous_words, index):
            return None
        if not _other_observations_unchanged(key['julius'], JULIUS,
                                             previous_words, index):
            return None
        text = new_manuscript[start:end]
        converted_a = self.cache.convert(ALPHABET, text)
        converted_j = self.cache.convert(JULIUS, text)
        cursor_a = sum(len(record['alphabet'])
                       for record in previous_words[:index])
        cursor_j = sum(record.get('tokens') or 0
                       for record in previous_words[:index])
        observation_a = _cell_observation(key['alphabet'], index, start, end)
        observation_j = _cell_observation(key['julius'], index, start, end)
        if observation_a is not None:
            ok, _, _, _ = _check_observation(
                observation_a, ALPHABET, start, end, converted_a, cursor_a)
            if not ok:
                return None
        if observation_j is not None:
            ok, _, _, _ = _check_observation(
                observation_j, JULIUS, start, end, converted_j, cursor_j)
            if not ok:
                return None
        if _whole_mismatch(key['alphabet'], ALPHABET, previous_words,
                           index, converted_a):
            return None
        if _whole_mismatch(key['julius'], JULIUS, previous_words, index,
                           converted_j):
            return None
        records = list(previous_words)
        records[index] = dict(records[index])
        records[index].update({
            'text': text,
            'alphabet': converted_a,
            'julius': converted_j,
            'tokens': julius_token_count(converted_j),
            'julius_tokens': julius_tokens(converted_j),
        })
        solution = dict(previous)
        solution['manuscript'] = new_manuscript
        solution['words'] = records
        solution['boundaries'] = [record['end'] for record in records[:-1]]
        result = Reconciliation()
        result['status'] = 'confirmed'
        result['ok'] = True
        result['manuscript'] = new_manuscript
        result['solutions'] = [solution]
        result['candidates'] = [{
            'manuscript': new_manuscript,
            'solution_count': 1,
            'failures': [],
            'incremental': True,
        }]
        boundaries_set = set(solution['boundaries'])
        result['confirmed'] = [
            {
                'start': record['start'],
                'end': record['end'],
                'text': record['text'],
                'alphabet': record['alphabet'],
                'julius': record['julius'],
                'tokens': record['tokens'],
                'boundary_after': record['end'] in boundaries_set,
            }
            for record in records
        ]
        result['diagnostics'] = {
            'confirmed': result['confirmed'],
            'ambiguous_positions': [],
            'failures': [],
        }
        result['explanation'] = (
            'one damaged word span rechecked against the same registered '
            'boundaries')
        self._last_solution = solution
        return result

    def check_tickets(self, tickets, manuscript=None, boundaries=None,
                      **kwargs):
        result = reconcile_tickets(tickets, manuscript=manuscript,
                                   boundaries=boundaries,
                                   max_solutions=self.max_solutions,
                                   cache=self.cache, **kwargs)
        self.last = result
        self._last_key = _call_key(manuscript, boundaries, kwargs, tickets)
        self._last_spans = _ticket_spans(self._last_key['alphabet'],
                                         self._last_key['julius'])
        self._last_solution = (result['solutions'][0]
                               if result.get('solutions') else None)
        if result.get('solutions'):
            result['solutions'][0]['manuscript'] = self._last_key['manuscript']
        return result

    def clear(self):
        self.cache.clear()
        self._last_key = None
        self._last_solution = None
        self._last_spans = None

    @property
    def stats(self):
        return {
            'hits': self.cache.hits,
            'misses': self.cache.misses,
            'evictions': self.cache.evictions,
            'entries': len(self.cache),
            'incremental_hits': self.incremental_hits,
            'incremental_fallbacks': self.incremental_fallbacks,
        }


def _first_diff(old, new):
    """First differing character index, found with C-speed slice compares."""
    if old == new:
        return None
    low, high = 0, len(old)
    while low < high:
        middle = (low + high) // 2
        if old[:middle + 1] == new[:middle + 1]:
            low = middle + 1
        else:
            high = middle
    return low


def _last_diff(old, new):
    """Last differing character index, found with C-speed slice compares."""
    if old == new:
        return None
    low, high = 0, len(old)
    while low < high:
        middle = (low + high + 1) // 2
        if old[middle:] == new[middle:]:
            high = middle - 1
        else:
            low = middle
    return low


def _other_observations_unchanged(raw, kind, records, skip_index):
    """Ensure no other ticket cell's value, count, or token range changed."""
    if raw is None:
        return True
    if not isinstance(raw, (list, tuple)) or len(raw) != len(records):
        return True
    cursor = 0
    for index, record in enumerate(records):
        start = record['start']
        end = record['end']
        observation = _cell_observation(raw, index, start, end)
        if index != skip_index and observation is not None:
            if kind == ALPHABET:
                count = len(record['alphabet'])
            else:
                count = record['tokens']
            if observation.value is not None:
                actual = record['alphabet'] if kind == ALPHABET else record['julius']
                if not _token_compare(kind, observation.value, actual):
                    return False
            if (observation.token_count is not None and
                    observation.token_count != count):
                return False
            if (observation.token_start is not None and
                    observation.token_start not in (cursor, cursor + 1)):
                return False
            if (observation.token_end is not None and
                    observation.token_end not in (cursor + count,
                                                  cursor + count + 1)):
                return False
        cursor += count
    return True


def _has_card_reference(raw):
    if isinstance(raw, Ticket):
        return any(word.card is not None for word in raw.words)
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, TicketWord) and item.card is not None:
                return True
            if isinstance(item, Mapping) and item.get('card') is not None:
                return True
    return False


def _cell_observation(raw, index, start, end):
    """Return the observation at *index* without normalising the whole ticket.

    Only range/value/count fields are needed; card links are handled by the
    full search path, which runs whenever the incremental path is unsafe.
    """
    if raw is None:
        return None
    if isinstance(raw, Ticket):
        if index >= len(raw.words):
            return None
        word = raw.words[index]
        if word.card is not None:
            return None
        if (word.start, word.end) != (start, end):
            return None
        return word
    if isinstance(raw, (list, tuple)):
        if index >= len(raw):
            return None
        item = raw[index]
        if isinstance(item, TicketWord):
            return item
        if _is_text(item):
            return TicketWord(index=index, start=None, end=None, value=item)
        if isinstance(item, Mapping):
            if item.get('card') is not None:
                return None
            span = _source_span(item)
            if span is not None and tuple(span) != (start, end):
                return None
            return TicketWord(index=index,
                              start=None if span is None else span[0],
                              end=None if span is None else span[1],
                              value=_as_text(_first(item, ('value', 'text',
                                                           'expected'))),
                              token_count=_first(item, ('token_count',
                                                        'count')),
                              token_start=_first(item, ('token_start',
                                                        'first_token')),
                              token_end=_first(item, ('token_end',
                                                      'last_token')))
        return None
    return None


def _whole_mismatch(raw, kind, previous_words, index, converted):
    """Check a whole-value ticket after replacing one word value."""
    whole = _whole_of(raw, kind)
    if whole is None:
        return False
    if kind == ALPHABET:
        joined = ''.join(
            converted if i == index else word['alphabet']
            for i, word in enumerate(previous_words))
        return joined != whole
    tokens = []
    for i, word in enumerate(previous_words):
        tokens.extend(julius_tokens(converted) if i == index
                      else word.get('julius_tokens') or
                      julius_tokens(word['julius']))
    return tokens != julius_tokens(whole)


def _whole_of(raw, kind):
    if raw is None:
        return None
    if isinstance(raw, Ticket):
        return raw.whole
    if isinstance(raw, Mapping):
        if raw.get('words') is None and raw.get('ticket') is None:
            value = _first(raw, ('whole', 'sentence', 'key', 'full'))
            if value is None:
                value = _first(raw, _value_field(kind))
            return _as_text(value)
        if raw.get('whole') is not None:
            return _as_text(raw.get('whole'))
    return None


def _call_key(manuscript, boundaries, kwargs, tickets=None):
    """Normalise the call arguments once and cache values needed per check."""
    manuscript_kw, boundaries_kw, alphabet_kw, julius_kw, tickets_kw, cards_kw, options = _normalise_kwargs(kwargs)
    if manuscript_kw is not None:
        manuscript = manuscript_kw
    if boundaries_kw is not None:
        boundaries = boundaries_kw
    alphabet = alphabet_kw
    julius = julius_kw
    cards = cards_kw
    if tickets is not None:
        pair_alphabet, pair_julius = _split_tickets(tickets)
        alphabet = alphabet or pair_alphabet
        julius = julius or pair_julius
    if tickets_kw is not None:
        pair_alphabet, pair_julius = _split_tickets(tickets_kw)
        alphabet = alphabet or pair_alphabet
        julius = julius or pair_julius
    manuscripts = _normalise_manuscript(manuscript)
    text = manuscripts[0]
    return {
        'manuscript': text,
        'candidates': tuple(manuscripts),
        'boundaries': tuple(_normalise_boundaries(boundaries, len(text))),
        'alphabet': alphabet,
        'julius': julius,
        'cards': cards,
        'options': options,
        'raw_boundaries': boundaries,
    }


def _same_shape(new_key, old_key):
    """True when call shapes or non-value cell locations changed."""
    if old_key is None:
        return False
    if (len(new_key['candidates']) != len(old_key['candidates'])
            or any(len(a) != len(b) for a, b in zip(new_key['candidates'],
                                                    old_key['candidates']))):
        return False
    if new_key['boundaries'] != old_key['boundaries']:
        return False
    if new_key['cards'] != old_key['cards']:
        return False
    return True


def _ticket_spans(alphabet, julius):
    """Extract per-word spans without building full normalised tickets."""
    spans_a = _source_spans(alphabet)
    spans_j = _source_spans(julius)
    if spans_a is None or spans_j is None:
        return None, None
    return spans_a, spans_j


def _source_spans(raw):
    """Read the ordered source spans a ticket fixes, or None.

    The incremental path only needs the spans of tickets whose words carry
    both endpoints.  Whole-value tickets, card references, and mixed cell
    forms fall back to a full normalisation on demand.
    """
    if raw is None:
        return None
    if isinstance(raw, Ticket):
        if any(word.start is None or word.end is None for word in raw.words):
            return None
        return tuple((word.start, word.end) for word in raw.words)
    if isinstance(raw, (list, tuple)) and raw:
        spans = []
        for item in raw:
            if isinstance(item, TicketWord):
                if item.start is None or item.end is None:
                    return None
                spans.append((item.start, item.end))
                continue
            if isinstance(item, Mapping):
                span = _source_span(item)
                if span is None or span[0] is None or span[1] is None:
                    return None
                spans.append((int(span[0]), int(span[1])))
                continue
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                if _is_index(item[0]) and _is_index(item[1]):
                    spans.append((int(item[0]), int(item[1])))
                    continue
            return None
        return tuple(spans)
    return None
def _json_output(result):
    payload = {
        'status': result['status'],
        'manuscript': result['manuscript'],
        'solutions': result['solutions'],
        'confirmed': result['confirmed'],
        'diagnostics': result['diagnostics'],
    }
    if result['status'] == 'ambiguous':
        payload['ambiguous_positions'] = result.get('ambiguous_positions', [])
        for key in ('divergent_position', 'boundary_divergence',
                    'confirmed_prefix'):
            if key in result:
                payload[key] = result[key]
    if result['status'] == 'incompatible':
        payload['failures'] = result.get('failures', [])
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ('-h', '--help'):
        print(__doc__ or 'reconcile jaconv transliteration tickets')
        return 0
    path = None
    for arg in argv:
        if arg == '--json' or arg == '-':
            continue
        path = arg
    if path is None:
        data = json.load(sys.stdin)
    else:
        with open(path, 'r', encoding='utf-8') as handle:
            data = json.load(handle)
    result = reconcile(
        data.get('manuscript') if data.get('manuscript') is not None
        else [data.get('candidate') or data.get('source') or data.get('text')],
        boundaries=data.get('boundaries'),
        alphabet=data.get('alphabet'),
        julius=data.get('julius'),
        cards=data.get('cards'),
    )
    print(_json_output(result))
    return 0 if result['status'] != 'incompatible' else 2


if __name__ == '__main__':  # pragma: no cover
    sys.exit(main())
