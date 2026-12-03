# edn_format #

Implements the [EDN format](https://github.com/edn-format/edn) in Python.

All features of EDN are implemented, including custom tagged elements.

![Build Status](https://github.com/swaroopch/edn_format/workflows/build/badge.svg)
[![PyPI version](https://img.shields.io/pypi/v/edn_format.svg)](https://pypi.org/project/edn_format/)

## Installation ##

    pip install edn_format

## Usage ##

```pycon
>>> import edn_format
>>> edn_format.dumps({1, 2, 3})
'#{1 2 3}'
>>> edn_format.loads("[1 true nil]")
[1, True, None]
>>> edn_format.loads_all("1 2 3 4")
[1, 2, 3, 4]
```


In general, `edn_format.loads(edn_format.dumps(obj)) == obj`. If this is
false, it may be a bug.

See `tests.py` for full details.

## Contributors ##

Special thanks to the following contributors for making this library
usable:

- [@bfontaine](https://github.com/bfontaine)
- [@marianoguerra](https://github.com/marianoguerra)
- [@bitemyapp](https://github.com/bitemyapp)
- [@jashugan](https://github.com/jashugan)
- [@exilef](https://github.com/exilef)

## FAQ ##

### Why immutable list & dict? ###

IIRC, it was related to https://github.com/edn-format/edn#rationale :

> edn will yield distinct object identities when read, unless a reader implementation goes out of its way to make such a promise. Thus **the resulting values should be considered immutable**, and a reader implementation should yield values that ensure this, to the extent possible.

## Warehouse reconciliation (`#inst` precision)

A precision-preserving inbound-warehouse reconciliation layer is included on top
of the unchanged `loads` reader: it keeps the original `#inst "YYYY"`,
`#inst "YYYY-MM"` and `#inst "YYYY-MM-DD"` strings and source positions, treats
them as whole-year / whole-month / single-day ranges, deduplicates repeated
receipts of the same original document, and reconciles signed count slips with
global complete arrangements (witnesses), min/max work-order queries and
unsatisfiable-core conflict reports.

See [`RECONCILE.md`](RECONCILE.md) for the semantics, EDN schema, Python API and
CLI. Quick start:

```bash
python warehouse_reconcile.py demo
python warehouse_reconcile.py run examples/jia_yi_ok
python -m unittest test_reconcile -v
```
