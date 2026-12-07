# unlzw3

[![ci](https://github.com/scivision/unlzw3/actions/workflows/ci.yml/badge.svg)](https://github.com/scivision/unlzw3/actions/workflows/ci.yml)
[![PyPi Download stats](http://pepy.tech/badge/unlzw3)](http://pepy.tech/project/unlzw3)

Pure Python decompression module for .Z files compressed using Unix compress utility.
Unlike the faster but Linux-specific
[unlzw](https://pypi.org/project/unlzw/)
using Python CFFI, `unlzw3` is slower but works on any platform that runs Python including Windows.

This is a purely Python adaptation of Mark Adler's
['unlzw' C function](http://mathematica.stackexchange.com/questions/60531/how-can-i-read-compressed-z-file-automatically-by-mathematica/60879#60879)
on Stackoverflow.
Python can be much slower than using any compiled utility for the same purpose.

## Usage

`unlzw3.unlzw(data)` takes LZW .Z compressed data as any type which can be converted to a bytearray (generally a string).
It returns a UTF-8 decoded string containing the decompressed data.

```python
import unlzw3
from pathlib import Path

uncompressed_data = unlzw3.unlzw(Path('file.Z').read_bytes())

# or

uncompressed_data = unlzw3.unlzw(Path('file.Z'))
```

## Marker index

`build_marker_index` builds a reusable, read-only index of marker patterns
inside an archive without ever retaining the decompressed byte stream. It
reproduces the original whole-volume greedy cataloguing rule (longest match at
each position, marker-table order breaking ties) in one streaming pass over the
compressed codes. A CLEAR code or a code-width change never resets the scan.

```python
from unlzw3 import build_marker_index

markers = [("ABAB", b"ABAB"), ("ABA", b"ABA"), ("BA", b"BA")]
index = build_marker_index(Path('file.Z').read_bytes(), markers)

result = index.query(1, 6)          # half-open decompressed range
result.counts                       # {name: count} for starts in [1, 6)
result.earliest                     # MarkerHit, or None when empty
result.earliest.start               # decompressed start coordinate
result.earliest.end                 # decompressed end coordinate
result.earliest.origins             # CodeOrigin per contributing compressed code
```

Each `CodeOrigin` gives the code's bit position and width inside the
compressed stream plus the half-open range of its emitted fragment that the
match actually uses, so a match spanning several codes is attributed to each
one. Queries only binary-search the retained arrays; the archive is not
re-decompressed and the scan is not restarted, so a query window whose right
edge cuts through a marker still counts that marker whenever it is complete in
the volume as a whole.


## Contributions

* reference C code: Mark Adler
* pure Python implemetation: [Brandon Owen](https://github.com/umeat/unlzw)
* modernization, test / CI and PyPi: Michael Hirsch
