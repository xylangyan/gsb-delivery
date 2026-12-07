Concise Binary Object Representation (CBOR) is a superset of JSON's schema that's faster and more compact.

* http://tools.ietf.org/html/rfc7049
* http://cbor.io/

This Python implementation provides loads()/dumps() like the json standard library.

Compare to Python 2.7.5's standard library implementation of json:

```
#!

serialized 50000 objects into 1163097 cbor bytes in 0.05 seconds (1036613.48/s) and 1767001 json bytes in 0.22 seconds (224772.48/s)
compress to 999179 bytes cbor.gz and 1124500 bytes json.gz
load 50000 objects from cbor in 0.07 secs (763708.80/sec) and json in 0.32 (155348.97/sec)
```

There is also a pure-python implementation which gets about 1/3 the speed of json's C augmented speed.

Tested in Python 2.7.5, 2,7.6, 3.3.3, 3.4.0, and 3.5.2

Available on pypi:

pip install cbor

---

For Go implementation, see:
https://github.com/brianolson/cbor_go

---

## Offline catalog backfill

`cbor.backfill` splices late records into existing CBOR catalogs without
re-encoding untouched bytes. Signed byte ranges are re-read at their original
file number, start and length; reservation byte strings lose only an approved
number of trailing zero bytes. A batch publishes all files or none.

```python
from cbor import Catalog, Append, SignedRange, Reservation, ReservationOccurrence, backfill

result = backfill(
    [Catalog("f1", data)],
    appends=[Append("f1", [0], values=[1, 2])],
    ranges=[SignedRange("f1", 54, 1, 7)],
    reservations=[
        Reservation("R", 1, [ReservationOccurrence("f1", 24, 4)]),
        Reservation("S", 1, [ReservationOccurrence("f1", 28, 26)]),
    ],
)
result.published        # False means nothing was published
result.files["f1"]      # complete new bytes for every original file
result.trims            # chosen trim per reservation number
```

From the command line:

```
python -m cbor.backfill_cli job.json --output-dir new-catalogs
```

The job JSON carries the same fields (`catalogs`, `appends`, `signed_ranges`,
`reservations`). Catalog data is hex encoded; append values are JSON values, or
`{"raw_cbor_hex": "..."}` for exact encoded bytes. Only definite-length arrays
and byte strings are accepted.
