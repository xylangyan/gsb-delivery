# rfc8785.py

<!--- BADGES: START --->
[![CI](https://github.com/trailofbits/rfc8785.py/actions/workflows/tests.yml/badge.svg)](https://github.com/trailofbits/rfc8785.py/actions/workflows/tests.yml)
[![PyPI version](https://badge.fury.io/py/rfc8785.svg)](https://pypi.org/project/rfc8785)
[![Packaging status](https://repology.org/badge/tiny-repos/python:rfc8785.svg)](https://repology.org/project/python:rfc8785/versions)
<!--- BADGES: END --->

A pure-Python, no-dependency implementation of [RFC 8785], a.k.a. JSON Canonicalization Scheme or JCS.

This implementation should be behaviorally comparable to
[Andrew Rundgren's reference implementation], with the following added constraints:

1. This implementation does not transparently convert non-`str` dictionary keys into
   strings. Users must explicitly perform this conversion.
1. No support for indentation, pretty-printing, etc. is provided. The output is always
   minimally encoded.
2. All APIs produce UTF-8-encoded `bytes` objects or `bytes` I/O.

## Installation

```bash
python -m pip install rfc8785
```

## Usage

See the full API documentation [here].

```python
import rfc8785

foo = {
    "key": "value",
    "another-key": 2,
    "a-third": [1, 2, 3, [4], (5, 6, "this works too")],
    "more": [None, True, False],
}

rfc8785.dumps(foo)
```

yields:

```python
b'{"a-third":[1,2,3,[4],[5,6,"this works too"]],"another-key":2,"key":"value","more":[null,true,false]}'
```

For direct serialization to an I/O sink, use `rfc8785.dump` instead:

```python
import rfc8785

with open("/some/file", mode="wb") as io:
    rfc8785.dump([1, 2, 3, 4], io)
```

### Streaming large packages

`dumps` needs the whole decoded object in memory. For a package that is too
large to hold at once, `canonicalize` drives a single forward-only pass over a
binary stream (the input is never seeked and never fully buffered). Object
members are spooled to temporary storage in source order and only emitted in
UTF-16 key order once the entire document has been validated; duplicate keys
(including differently-escaped forms of the same key) are rejected. The result
pairs the signed bytes with a cross-reference between every member's original
byte span and its canonical byte span.

```python
from rfc8785 import canonicalize

with open("big-package.json", "rb") as source:
    result = canonicalize(source, chunk_size=65536)

result.canonical            # signed RFC 8785 bytes
for location in result.locations:
    location.key            # decoded member name
    location.key_span       # original bytes of the key token
    location.value_span     # original bytes of the value token
    location.canonical_span # bytes of "key":value in the signed output
```

Use `CanonicalStream` directly when even the canonical output must not be
materialized at once. After `run()` succeeds, `iter_output` / `write_output`
release the signed bytes in bounded blocks; if validation only fails at the
end of the package, no partial output is published and the error carries
`position` and `object_position` byte offsets.

```python
from rfc8785 import CanonicalStream

with open("big-package.json", "rb") as source, open("signed.json", "wb") as out:
    with CanonicalStream(source, chunk_size=65536) as stream:
        stream.run()
        stream.write_output(out)
        locations = stream.locations
```

All APIs raise `rfc8785.CanonicalizationError` or a subclass on serialization failures.

## Licensing

Apache License, Version 2.0.

Where noted, parts of this implementation are adapted from [Andrew Rundgren's reference implementation], which is also licensed under the Apache License, Version 2.0.

[RFC 8785]: https://datatracker.ietf.org/doc/html/rfc8785

[Andrew Rundgren's reference implementation]: https://github.com/cyberphone/json-canonicalization/tree/master/python3

[here]: https://trailofbits.github.io/rfc8785.py
