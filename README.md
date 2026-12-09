# pyunormalize
The `pyunormalize` package is a pure-Python, zero-dependency implementation of the Unicode normalization algorithm.

It supports the four standard Unicode normalization forms:

- NFC
- NFD
- NFKC
- NFKD

The package uses generated lookup tables derived from the Unicode Character Database (UCD) for Unicode&nbsp;18.0.0, released in September&nbsp;2026. It is therefore independent of the `unicodedata` module and the specific Unicode database version bundled with the Python runtime on which it is installed.

All four normalization forms are tested against the official Unicode [`NormalizationTest.txt`](https://www.unicode.org/Public/18.0.0/ucd/NormalizationTest.txt) test file.

### Requirements

Python 3.9 or newer.

### Installation
Install the package with:
```shell
pip install pyunormalize
```

Upgrade to the latest version with:
```shell
pip install --upgrade pyunormalize
```

### Public API
The public API exposes the four normalization functions and a generic dispatcher:
```python
from pyunormalize import NFC, NFD, NFKC, NFKD, normalize
```

It also exposes a normalization-aware search API:
```python
from pyunormalize import Match, Searcher, find, verify
```

It also exposes constants for the Unicode version in use:
```python
from pyunormalize import UCD_VERSION, UNICODE_VERSION
```

Note that `UCD_VERSION` and `UNICODE_VERSION` are aliases referring to the same version string (`'18.0.0'`).

### Usage examples
Below are practical examples illustrating how to normalize Unicode strings using either dedicated functions or the generic dispatcher.

#### Dedicated functions
Use the convenience functions `NFC`, `NFD`, `NFKC`, or `NFKD` for direct normalization:
```python
from pyunormalize import NFC, NFD, NFKC, NFKD

text = "désaﬃliât"
assert text == NFC(text)

def hex_repr(string):
    return " ".join([f"{ord(c):04X}" for c in string])

print(f"NFD  : {hex_repr(NFD(text))}")
print(f"NFKD : {hex_repr(NFKD(text))}")

print(f"NFC  : {hex_repr(NFC(text))}")
print(f"NFKC : {hex_repr(NFKC(text))}")
```

Output:
```text
NFD  : 0064 0065 0301 0073 0061 FB03 006C 0069 0061 0302 0074
NFKD : 0064 0065 0301 0073 0061 0066 0066 0069 006C 0069 0061 0302 0074
NFC  : 0064 00E9 0073 0061 FB03 006C 0069 00E2 0074
NFKC : 0064 00E9 0073 0061 0066 0066 0069 006C 0069 00E2 0074
```

#### Generic `normalize` function
When the normalization form is specified dynamically at runtime, use `normalize(form, text)`:

```python
from pyunormalize import normalize

text = "ﬂuﬃness"

# The `form` parameter accepts "NFC", "NFD", "NFKC", or "NFKD" (case-sensitive)
nfkd_text = normalize("NFKD", text)

print(nfkd_text)
```

Output:
```text
fluffiness
```

#### Normalization-aware search
The `find()` function locates occurrences of a search term inside a UTF-8 document while ignoring differences between equivalent Unicode representations. Both the document and the term are conceptually converted to the chosen normalization form, and matching happens in that normalized space:
```python
from pyunormalize import find

# Matches "é" whether the document stores it composed or decomposed
find("NFC", "é", "café".encode("utf-8"))
```

Each resulting `Match` reports:
- `norm_start` / `norm_end`: the half-open range of the hit in the normalized text (code point offsets);
- `spans`: every half-open byte range of the original UTF-8 document that genuinely contributes to the hit (adjacent ranges are coalesced; non-contributing bytes in between are excluded);
- `extractable`: a half-open byte range of the original document that, taken on its own, normalizes to exactly the hit, or `None` when no such contiguous slice exists (for example one half of the `ﬀ` ligature, or an `á` composed from non-adjacent characters). Such hits still report their source spans and remain distinguishable from misses via `is_extractable`.

For long documents, the `Searcher` class processes the input incrementally in a single sequential pass:
```python
from pyunormalize import Searcher

searcher = Searcher("NFKC", "ﬃ", page_size=64)
for chunk in stream:            # chunks may split UTF-8 sequences
    matches = searcher.feed(chunk)
matches = searcher.finish()     # flush the tail
```

Confirmed matches are identical for every chunking and can be read while the tail of the document is still incomplete; the `pending` property reports whether the tail is still unstable. Resident memory stays bounded by the unconfirmed boundary region, the search term, and the output page size. Results reference original byte ranges only, so they can be re-verified against the original bytes at any time with `verify()`.

### Related resources
This implementation is based on the following resources:
- [The Unicode Standard, Version 18.0 – Core Specification, Section&nbsp;3.11: “Normalization Forms”](https://www.unicode.org/versions/Unicode18.0.0/core-spec/chapter-3/#G49537)
- [Unicode Standard Annex #15: “Unicode Normalization Forms,” revision&nbsp;58](https://www.unicode.org/reports/tr15/tr15-58.html)

### Changelog
See the [CHANGELOG](https://github.com/mlodewijck/pyunormalize/blob/master/CHANGELOG.md) for the latest updates and changes.

### Licenses
The code is available under the terms of the [MIT License](https://github.com/mlodewijck/pyunormalize/blob/master/LICENSE).

The use of Unicode data files is governed by the [UNICODE TERMS OF USE](https://www.unicode.org/copyright.html). Further specifications of rights and restrictions pertaining to the use of the Unicode data files and software can be found in the [Unicode License v3](https://www.unicode.org/license.txt), a copy of which is included as [`UNICODE-LICENSE`](https://github.com/mlodewijck/pyunormalize/blob/master/UNICODE-LICENSE).
