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

### Batch excerpts
`batch_excerpt` selects one approved half-open UTF-8 byte interval per voucher
from original page bytes. A candidate interval is usable only when both
endpoints lie on UTF-8 character boundaries and normalizing the extracted
substring on its own with the voucher's form reproduces the voucher text.

```python
from pyunormalize import batch_excerpt

pages = {"page-1": "ﬃffi"}

vouchers = [
    {
        "text": "ffi",
        "form": "NFKC",
        "candidates": [
            ("page-1", 0, 3, 2),  # the ligature ﬃ, cost 2
            ("page-1", 3, 6, 1),  # the literal ffi, cost 1
        ],
    },
    {
        "text": "fi",
        "form": "NFKC",
        "candidates": [("page-1", 4, 6, 0)],
    },
]

result = batch_excerpt(pages, vouchers)

assert result.total_cost == 2
assert result[0].interval == (0, 3)
assert result[0].excerpt == b"\xEF\xAC\x83"
assert result[1].excerpt == b"fi"
```

The returned excerpts preserve the exact original bytes and can be rechecked
with `verify(result, pages)`. If one voucher has no usable interval,
`NoUsableExcerpt` is raised. If every voucher is individually usable but no
byte-disjoint allocation exists, `ExcerptConflict` is raised instead.

### Related resources
This implementation is based on the following resources:
- [The Unicode Standard, Version 18.0 – Core Specification, Section&nbsp;3.11: “Normalization Forms”](https://www.unicode.org/versions/Unicode18.0.0/core-spec/chapter-3/#G49537)
- [Unicode Standard Annex #15: “Unicode Normalization Forms,” revision&nbsp;58](https://www.unicode.org/reports/tr15/tr15-58.html)

### Changelog
See the [CHANGELOG](https://github.com/mlodewijck/pyunormalize/blob/master/CHANGELOG.md) for the latest updates and changes.

### Licenses
The code is available under the terms of the [MIT License](https://github.com/mlodewijck/pyunormalize/blob/master/LICENSE).

The use of Unicode data files is governed by the [UNICODE TERMS OF USE](https://www.unicode.org/copyright.html). Further specifications of rights and restrictions pertaining to the use of the Unicode data files and software can be found in the [Unicode License v3](https://www.unicode.org/license.txt), a copy of which is included as [`UNICODE-LICENSE`](https://github.com/mlodewijck/pyunormalize/blob/master/UNICODE-LICENSE).
