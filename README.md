# fingerprints

**UPDATE 2025-05: the next generation of the `fingerprints` codebase is now included in `rigour`. See the documentation here: https://opensanctions.github.io/rigour/names/. This library is now UNMAINTAINED.**

This library helps with the generation of fingerprints for entity data. A fingerprint
in this context is understood as a simplified entity identifier, derived from it's
name or address and used for cross-referencing of entity across different datasets.

## Usage

```python
import fingerprints

fp = fingerprints.generate('Mr. Sherlock Holmes')
assert fp == 'holmes sherlock'

fp = fingerprints.generate('Siemens Aktiengesellschaft')
assert fp == 'ag siemens'

fp = fingerprints.generate('New York, New York')
assert fp == 'new york'
```

## Provenance receipts

`fingerprint_trace()` is an optional companion to `generate()`/`fingerprint()`.
It keeps the fingerprint value exactly as the original API returns it and adds
a receipt describing how the name was formed: every result word lists the
literal occurrences it was folded from, with non-overlapping, half-open UTF-8
byte ranges measured against the complete original name.

```python
from fingerprints import fingerprint_trace

trace = fingerprint_trace('Fóo (Depot) Foo International Limited')
trace.fingerprint  # 'foo intl ltd'
trace.words[0].word              # 'foo'
trace.words[0].sources           # SourceSpan(0, 4, 'Fóo'), SourceSpan(13, 16, 'Foo')
trace.deletions                  # DeletionSpan(5, 12, '(Depot)', reason='brackets')
```

With `keep_order=True`, repeated words stay separate and keep their own
occurrence; with `keep_brackets=True`, bracketed words enter the fingerprint
with their own ranges instead of being recorded as bracket deletions. The
receipt is descriptive only: it never merges legal entities based on word
shapes. `preview_correction()` keeps the receipt of the original name and
previews the occurrences and result words added or withdrawn by a controlled
byte-range correction, re-checking neighbouring words whose positions moved.

## Company type names

A significant part of what `fingerprints` does it to recognize company legal form
names. For example, `fingerprints` will be able to simplify `Общество с ограниченной ответственностью` to `ООО`, or `Aktiengesellschaft` to `AG`. The required database
is based on two different sources:

* A [Google Spreadsheet](https://docs.google.com/spreadsheets/d/1Cw2xQ3hcZOAgnnzejlY5Sv3OeMxKePTqcRhXQU8rCAw/edit?ts=5e7754cf#gid=0) created by OCCRP.
* The ISO 20275: [Entity Legal Forms Code List](https://www.gleif.org/en/about-lei/code-lists/iso-20275-entity-legal-forms-code-list)

Wikipedia also maintains an index of [types of business entity](https://en.wikipedia.org/wiki/Types_of_business_entity).

## See also

* [Clustering in Depth](https://github.com/OpenRefine/OpenRefine/wiki/Clustering-In-Depth), part of the OpenRefine documentation discussing how to create collisions in data clustering.
* [probablepeople](https://github.com/datamade/probablepeople), parser for western names made by the brilliant folks at datamade.us.
* The study [Developing a Legal Form Classification and Extraction Approach For Company Entity Matching](https://www.tib-op.org/ojs/index.php/bis/article/view/44) by Kruse et al. (2021) investigates four approaches for identifying and classifying legal forms in company names.
* List of Legal Forms from [AnaCredit dataset](https://www.ecb.europa.eu/stats/ecb_statistics/anacredit/html/index.en.html) by ECB (one of the Annexes).
* [Transformer-based Entity Legal Form Classification](https://arxiv.org/pdf/2310.12766) by Arimond et al. (2023).

