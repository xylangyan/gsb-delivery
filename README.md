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

## Segmented delivery to multiple receivers

When one canonical document must be pushed to two receivers that may accept
only part of each offer (or none while busy), use `DeliverySession`. The data
tree is supplied once when the session is opened; the tree is traversed exactly
once and the same canonical byte stream is fanned out to every receiver. Each
receiver is billed by the count its `write` call actually returns, and the
`lead` parameter caps how far the fastest path may run ahead of the slowest
accepted prefix (the "handoff lead"). A short write or a zero-byte acceptance
is ordinary progress, not a document failure; call `pump` again after the
receiver can continue.

```python
import rfc8785

document = {"\U0001F517": "中", "\uE000": True}  # 25 canonical bytes; 🔗 sorts first

session = rfc8785.DeliverySession(
    document,
    {"front": front_receiver, "back": back_receiver},
    lead=3,
)
while session.report().status is rfc8785.DeliveryStatus.RUNNING:
    session.pump()

report = session.report()
report.receipt("front").accepted        # bytes truly accepted by the front device
report.receipt("front").received_range  # ByteRange(0, accepted)
report.receipt("front").status           # "completed" | "active" | "exited" | "failed"
report.receipt("front").digest          # sha256 hex of the full document on completion
```

Per-path receipts retain the actual received range, a final SHA-256 digest for
successful paths, the accepted count for paths explicitly exited via
`session.exit_path(name)`, and the serialization error plus retained prefix
counts when an invalid document (for example an out-of-domain integer) fails
late. A failed document never produces a completion digest; opening the next
document (or using `rfc8785.DeliveryBook`) starts from fresh receipts.

For plain bounded-chunk iteration without fan-out, use
`rfc8785.canonical_chunks(obj, chunk_size=...)`; the one-call
`rfc8785.deliver(obj, receivers, lead=...)` runs a session to its terminal
report. The streaming emitter keeps extra pending memory bounded by
`max_pending_bytes` (defaulting to `chunk_size`), including for a single very
large string. The existing `dump` and `dumps` APIs keep their exact behavior
and error raises.

All APIs raise `rfc8785.CanonicalizationError` or a subclass on serialization failures.

## Licensing

Apache License, Version 2.0.

Where noted, parts of this implementation are adapted from [Andrew Rundgren's reference implementation], which is also licensed under the Apache License, Version 2.0.

[RFC 8785]: https://datatracker.ietf.org/doc/html/rfc8785

[Andrew Rundgren's reference implementation]: https://github.com/cyberphone/json-canonicalization/tree/master/python3

[here]: https://trailofbits.github.io/rfc8785.py
