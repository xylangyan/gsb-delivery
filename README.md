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

## Versioned key stores

`normality.KeyStore` persists search keys generated with `normalize()` for a
large batch of original values, and versions the unicode category
replacement rules used to compute them. Confirmed rules, an in-progress
batch, and historical versions are isolated from each other: a draft
`Revision` is edited privately and only becomes visible once committed,
while readers pinned to an older version keep getting their own results.

```python
from normality import KeyStore
from normality.constants import UNICODE_CATEGORIES

store = KeyStore.create("keys.db", dict(UNICODE_CATEGORIES))
store.generate(originals)  # bulk-generate persisted keys (version 1)

revision = store.begin_revision()  # isolated draft of the confirmed rules
revision.set("Po", None)  # delete punctuation instead of spacing it
result = revision.commit()  # partial recompute, returns actual changes
for change in result.changes:
    print(change.original, change.old_key, "->", change.new_key)

store.lookup("Müller")  # key at the confirmed version
store.at_version(1).lookup("Müller")  # key at a historical version
store.history("Müller")  # every recorded key change for the original
```

Keys are committed to disk in chunks, so results committed before a
failure survive; an interrupted revision can be finished with
`store.resume()` (or discarded with `store.abort()`). Re-opening a store
re-validates its metadata, and `store.verify()` re-checks the full
persisted history. A partial revision only recomputes originals whose
characters belong to the categories that actually changed, so correcting
a few character classes in a million-record batch costs a fraction of a
full regeneration. Originals that normalize to the same key remain
individually retrievable via `lookup()` and `find_originals()`.

## License

``normality`` is open source, licensed under a standard MIT license (included in this repository as ``LICENSE``).
