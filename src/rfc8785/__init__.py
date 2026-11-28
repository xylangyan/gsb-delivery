"""
The `rfc8785` APIs.

See [RFC 8785](https://datatracker.ietf.org/doc/html/rfc8785) for a full
definition of the JSON Canonicalization Scheme.

## Quick start

```python
import rfc8785

rfc8785.dumps({"anything that can be json serialized": "here"})
```

For packages too large to decode into memory at once, `canonicalize`
drives a single forward-only pass over a binary JSON stream and produces
the signed bytes together with a source/output position cross-reference:

```python
from rfc8785 import canonicalize

with open("big-package.json", "rb") as source:
    result = canonicalize(source)
result.canonical
result.locations
```
"""

__version__ = "0.1.4"

from ._impl import CanonicalizationError, FloatDomainError, IntegerDomainError, dump, dumps
from ._streaming import (
    CanonicalizationResult,
    CanonicalStream,
    DuplicateKeyError,
    KeyLocation,
    Span,
    StreamingCanonicalizationError,
    canonicalize,
)

__all__ = [
    "CanonicalizationError",
    "CanonicalizationResult",
    "CanonicalStream",
    "DuplicateKeyError",
    "FloatDomainError",
    "IntegerDomainError",
    "KeyLocation",
    "Span",
    "StreamingCanonicalizationError",
    "canonicalize",
    "dump",
    "dumps",
]
