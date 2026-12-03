# -*- coding: utf-8 -*-
"""ISBN normalization for the edition-relation audit.

The ledger only books a title under an ISBN-13 that *isbnlib* itself can
validate (the same ``EAN13`` gate used by :func:`isbnlib.editions`).
ISBN-10 writings are converted to their equivalent ISBN-13 so that two
receipts describing the same book collapse to one book node.
"""

from __future__ import annotations

from typing import Optional

from isbnlib._core import EAN13, to_isbn10

ISBN13_LEN = 13
MIN_INDEPENDENT_SOURCES = 2


def normalize_isbn(raw: Optional[str]) -> Optional[str]:
    """Return the canonical ISBN-13 for ``raw`` or ``None`` if isbnlib rejects it.

    Accepts ISBN-10/ISBN-13 strings with hyphens/spaces and the ``X`` check
    digit.  The validation/checksum logic is isbnlib's own ``EAN13``.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    ean = EAN13(text)
    return ean or None


def is_valid_isbn(raw: Optional[str]) -> bool:
    """True when isbnlib can verify ``raw`` as a real ISBN."""
    return normalize_isbn(raw) is not None


def isbn10_of(isbn13: str) -> Optional[str]:
    """Return the ISBN-10 equivalent of a canonical ISBN-13 (or None)."""
    if not isbn13:
        return None
    value = to_isbn10(isbn13)
    return value or None


def book_label(ledger_books: dict, isbn13: Optional[str]) -> str:
    """Human label (e.g. ``A``) for an ISBN-13 from the ledger book map."""
    if not isbn13:
        return "?"
    info = (ledger_books or {}).get(isbn13)
    if info and info.get("label"):
        return str(info["label"])
    return isbn13
