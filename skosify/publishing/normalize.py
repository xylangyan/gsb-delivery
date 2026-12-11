# -*- coding: utf-8 -*-
"""Canonical lookup keys.

The old library's search entrance is NFC-normalized and case-insensitive.
All lookup slots in this module go through the same function, so a slot is
independent of the concrete spelling (composed/decomposed) and letter case.
"""

import unicodedata


def normalize_lookup_key(value):
    """Return the canonical lookup key for a literal or URI key.

    The result is Unicode NFC followed by case folding.  It is deliberately
    not whitespace-trimmed: whitespace is part of a label.
    """
    return unicodedata.normalize("NFC", str(value)).casefold()


def is_same_slot(left, right):
    """Return True when two raw strings occupy the same lookup slot."""
    return normalize_lookup_key(left) == normalize_lookup_key(right)
