"""Stored sensor pages: packed bytes, footers, and effective bit views.

A page keeps its original packed bytes plus a footer stating how many of
those bits actually carry codes.  The trailing padding bits never take
part in decoding.  Pages may be built from previously registered byte
fragments, so pages that repeat identical fragments share storage instead
of regenerating an expanded payload per symbol arrangement.
"""

from bitarray import bitarray

__all__ = ['Page', 'FragmentStore', 'PageStore']


class Page:
    """One archived page.

    data:    packed bytes (the original on-disk fragment).
    nbits:   number of effective bits given by the original footer.
    page_no: original page number carried through to the ledger.
    """

    __slots__ = ('data', 'nbits', 'page_no')

    def __init__(self, data, nbits, page_no):
        data = bytes(data)
        if nbits < 0 or nbits > 8 * len(data):
            raise ValueError('nbits %d outside byte capacity of %d bytes'
                             % (nbits, len(data)))
        self.data = data
        self.nbits = nbits
        self.page_no = page_no

    def effective_bits(self):
        """Return the effective bit view, padding tail bits excluded."""
        bits = bitarray(buffer=self.data, endian='big')
        return bits[:self.nbits]

    def bit_interval_bytes(self, start, end):
        """Map a half-open effective bit interval back to source bytes.

        Returns (byte_offset, span_bytes, head_skip, tail_keep) where
        head_skip is the number of dropped bits inside the first byte and
        tail_keep is the number of used bits inside the last byte.  An
        empty interval returns an empty span at the byte of ``start``.
        """
        if not 0 <= start <= end <= self.nbits:
            raise ValueError('interval [%d, %d) outside [0, %d)'
                             % (start, end, self.nbits))
        first_byte = start >> 3
        if end == start:
            return first_byte, b'', start & 7, 0
        last_byte = (end - 1) >> 3
        head_skip = start & 7
        tail_keep = end - (last_byte << 3)
        span = self.data[first_byte:last_byte + 1]
        return first_byte, bytes(span), head_skip, tail_keep


class FragmentStore:
    """Registry of identical byte fragments shared by repeated pages.

    A long page composed of repeated fragments stores each distinct
    fragment once; pages only remember (fragment_id, repeat) references.
    Bit-position lookups walk the fragment table directly instead of
    materialising every prefix.
    """

    def __init__(self):
        self._fragments = {}       # bytes -> fragment id
        self._by_id = []           # id -> bytes

    def register(self, fragment):
        fragment = bytes(fragment)
        fragment_id = self._fragments.get(fragment)
        if fragment_id is None:
            fragment_id = len(self._by_id)
            self._fragments[fragment] = fragment_id
            self._by_id.append(fragment)
        return fragment_id

    def fragment(self, fragment_id):
        return self._by_id[fragment_id]

    def __len__(self):
        return len(self._by_id)


class PageStore:
    """Holds pages, optionally assembled from registered fragments."""

    def __init__(self, fragments=None):
        self.fragments = fragments or FragmentStore()
        self._pages = {}                       # page_no -> Page or None
        self._nbits = {}                       # page_no -> effective bits
        self._composition = {}                 # page_no -> [(id, repeat)]

    def add_page(self, page_no, data, nbits):
        page = Page(data, nbits, page_no)
        self._pages[page_no] = page
        self._nbits[page_no] = nbits
        fragment_id = self.fragments.register(page.data)
        self._composition[page_no] = [(fragment_id, 1)]
        return page

    def add_repeated_page(self, page_no, pieces, nbits):
        """Register a page built from (fragment_id, repeat) pieces.

        The repeated content is never expanded into a fresh full-text
        buffer here; the materialised Page is assembled lazily on demand.
        """
        composition = []
        total_bytes = 0
        for fragment_id, repeat in pieces:
            if repeat <= 0:
                raise ValueError('repeat must be positive, got %d' % repeat)
            fragment = self.fragments.fragment(fragment_id)
            composition.append((fragment_id, repeat))
            total_bytes += repeat * len(fragment)
        if nbits > 8 * total_bytes:
            raise ValueError('nbits %d exceeds assembled capacity %d'
                             % (nbits, total_bytes))
        self._composition[page_no] = composition
        self._nbits[page_no] = nbits
        self._pages[page_no] = None
        return total_bytes

    def get_page(self, page_no):
        try:
            page = self._pages[page_no]
        except KeyError:
            raise KeyError('unknown page: %r' % (page_no,))
        if page is None:
            data = b''.join(self.fragments.fragment(fid) * repeat
                            for fid, repeat in self._composition[page_no])
            page = Page(data, self._nbits[page_no], page_no)
            self._pages[page_no] = page
        return page

    def locate_fragment(self, page_no, bit_pos):
        """Find the registered fragment covering bit_pos without expanding
        prefixes: returns (fragment_id, bit offset inside that fragment)."""
        nbits = self._nbits[page_no]
        if not 0 <= bit_pos < nbits:
            raise ValueError('bit_pos %d outside [0, %d) of page %r'
                             % (bit_pos, nbits, page_no))
        cursor = 0
        for fragment_id, repeat in self._composition[page_no]:
            frag_bits = 8 * len(self.fragments.fragment(fragment_id))
            block = frag_bits * repeat
            if bit_pos < cursor + block:
                offset = bit_pos - cursor
                return fragment_id, offset % frag_bits
            cursor += block
        raise AssertionError('fragment walk exhausted inside page %r'
                             % (page_no,))
