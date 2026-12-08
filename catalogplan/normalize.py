"""Receiver-side file name normalization.

The receiving end of the catalog folds visually different names onto the
same actual file name (case-insensitive, Unicode-normalizing filesystems
such as APFS/HFS+/NTFS, Windows-style trailing dot/space trimming).
Collision checks must therefore be done on the *normalized* form of every
receiving name, not on the raw template output.

Normalization v1 rules, applied per path component (both ``/`` and ``\\``
are treated as separators):

1. Unicode NFC composition (so ``é`` and ``e + ́`` fold together).
2. Surrounding whitespace is stripped; trailing dots are stripped
   (Windows semantics), then whitespace is stripped again.
3. Unicode case folding (``str.casefold``), so ``Foundation.fb2`` and
   ``FOUNDATION.FB2`` fold together.
4. Empty components and ``.`` components are dropped, so ``a/./b`` and
   ``a//b`` fold to ``a/b``.
"""

import re
import unicodedata

NORMALIZATION_VERSION = 'receiver-fold-v1'

_SEPARATOR_RE = re.compile(r'[/\\]+')


def normalize_receiver_name(name):
    """Return the receiver-side folded form of a catalog-relative name."""
    parts = []
    for raw in _SEPARATOR_RE.split(name):
        part = unicodedata.normalize('NFC', raw)
        part = part.strip().rstrip('.').strip()
        part = part.casefold()
        if part in ('', '.'):
            continue
        parts.append(part)
    return '/'.join(parts)


def is_unsafe_name(name):
    """True if a receiving name could escape the catalog directory."""
    if not name or name.startswith(('/', '\\')):
        return True
    if len(name) >= 2 and name[1] == ':':  # windows drive letter
        return True
    for part in _SEPARATOR_RE.split(name):
        if part.strip() == '..':
            return True
    return False
