# normality

[![build](https://github.com/pudo/normality/actions/workflows/build.yml/badge.svg)](https://github.com/pudo/normality/actions/workflows/build.yml)

Normality is a Python micro-package that contains a small set of text normalization functions for easier re-use. These functions accept a snippet of unicode or utf-8 encoded text and remove various classes of characters, such as diacritics, punctuation etc. This is useful as a preparation to further text analysis.

**WARNING**: As of version 3.0, `normality` requires `pyicu` as a mandatory dependency. If you cannot install `pyicu`, consider using `normality < 3.0.0`.

## Example

```python
# coding: utf-8
from normality import normalize, slugify, collapse_spaces, ascii_text, latinize_text

text = normalize('Nie wieder "Grüne Süppchen" kochen!')
assert text == 'nie wieder grune suppchen kochen'

slug = slugify('My first blog post!')
assert slug == 'my-first-blog-post'

text = 'this \n\n\r\nhas\tlots of \nodd spacing.'
assert collapse_spaces(text) == 'this has lots of odd spacing.'
```

## Script audits

`audit_scripts` checks raw label text for mixed writing systems *before* any
transliteration. It catches look-alikes such as a Cyrillic ``С`` inside an
otherwise Latin part number, which `normalize` would silently fold together:

```python
from normality import audit_scripts, normalize

profiles = [
    {"sku": ["latin"]},
    {"sku": ["latin", "cyrillic"]},
]

result = audit_scripts({"sku": "AС-10"}, profiles)  # Cyrillic С
assert result.possible_profiles == ()
proof = result.shortest_violation()
assert (proof.text, proof.start, proof.end) == ("С", 1, 2)

# normalize() still produces a search key alongside the audit.
assert normalize("AС-10") == "aс 10"```

A profile maps each field role to the scripts it accepts. A submission may
use only one profile, but a role may list several scripts and a profile may
name a typology such as `"alphabet"`. A word is accepted when all of its
script-bearing letters can jointly select one allowed script; ambiguous words
keep every shared script until another field narrows the profile. Digits,
hyphens and other script-neutral characters stay in place, combining marks
follow their letter, and an orphan mark is reported at its raw offset.

```python
result = audit_scripts("AC-10", [{"sku": ["latin"]}])
assert result.is_consistent
assert result.words[0].scripts == frozenset({2})  # LATIN
```

## License

``normality`` is open source, licensed under a standard MIT license (included in this repository as ``LICENSE``).
