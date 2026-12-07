"""
Ordered key/value container for ``Map`` columns.

ClickHouse ``Map`` keys are not required to be unique: the native wire
format keeps every ``(key, value)`` pair in arrival order, including
duplicate keys. A plain Python ``dict`` cannot represent that shape
because inserting the same key twice only keeps the last value.

:class:`OrderedMap` stores the pairs as an ordered sequence while still
looking enough like a mapping for the column write path. It is opt-in:
the default ``Map`` interface still reads and writes ``dict``.
"""


class OrderedMap(object):
    __slots__ = ('_pairs',)

    def __init__(self, pairs=()):
        self._pairs = [(key, value) for key, value in pairs]

    @classmethod
    def of(cls, *pairs):
        """Build an OrderedMap from positional ``(key, value)`` pairs."""
        return cls(pairs)

    @classmethod
    def from_dict(cls, mapping):
        return cls(mapping.items())

    def append(self, key, value):
        """Append one pair; duplicate keys are kept, never overwritten."""
        self._pairs.append((key, value))
        return self

    def pop_at(self, index):
        """Remove and return the pair at positional ``index``."""
        return self._pairs.pop(index)

    def items(self):
        return list(self._pairs)

    def keys(self):
        return [key for key, _ in self._pairs]

    def values(self):
        return [value for _, value in self._pairs]

    def to_dict(self):
        # Collapse duplicate keys to the last value, matching dict
        # semantics for callers that explicitly ask for the lossy view.
        result = {}
        for key, value in self._pairs:
            result[key] = value
        return result

    def __len__(self):
        return len(self._pairs)

    def __iter__(self):
        for key, _ in self._pairs:
            yield key

    def __contains__(self, key):
        return any(k == key for k, _ in self._pairs)

    def __getitem__(self, key):
        # Dict-compatible lookup: duplicate keys resolve to the last
        # pair carrying that key.
        for k, value in reversed(self._pairs):
            if k == key:
                return value
        raise KeyError(key)

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def __eq__(self, other):
        if isinstance(other, OrderedMap):
            return self._pairs == other._pairs
        if isinstance(other, dict):
            return self.to_dict() == other
        return NotImplemented

    def __ne__(self, other):
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __repr__(self):
        return 'OrderedMap({!r})'.format(self._pairs)
