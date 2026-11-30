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

## Company type names

A significant part of what `fingerprints` does it to recognize company legal form
names. For example, `fingerprints` will be able to simplify `Общество с ограниченной ответственностью` to `ООО`, or `Aktiengesellschaft` to `AG`. The required database
is based on two different sources:

* A [Google Spreadsheet](https://docs.google.com/spreadsheets/d/1Cw2xQ3hcZOAgnnzejlY5Sv3OeMxKePTqcRhXQU8rCAw/edit?ts=5e7754cf#gid=0) created by OCCRP.
* The ISO 20275: [Entity Legal Forms Code List](https://www.gleif.org/en/about-lei/code-lists/iso-20275-entity-legal-forms-code-list)

Wikipedia also maintains an index of [types of business entity](https://en.wikipedia.org/wiki/Types_of_business_entity).

## Registration reconciliation

`fingerprints.generate` is a loose match: words are sorted and de-duplicated, so it
recalls candidate registrations but cannot decide whether a recalled registration
number may be written back. `fingerprints.reconcile` performs that second, strict
step for a batch of supplier roster rows.

Brands are compared on the original wording: case and surplus whitespace are
ignored while word order and repeated words are kept. A trailing word is treated
as a registered form only when the chosen template reading recognises it (or when
the row explicitly annotates its form tokens), and only those form tokens are run
through the caller-supplied alias table. Each supplier template may have several
readings, but all rows of one template in a batch must use the same reading. One
legal-entity number always resolves to one registration number, two different
legal-entity numbers may never share one registration number, and a number is
written only when every simultaneously satisfiable interpretation points at it.

```python
from fingerprints.reconcile import (
    RegistryEntry, RosterRow, Template, TemplateReading, reconcile, WRITE,
)

limited_in_brand = TemplateReading("limited_in_brand", "Limited stays in brand", ())
limited_as_form = TemplateReading("limited_as_form", "Limited equals Ltd", (("limited",),))
templates = [Template("tpl", [limited_in_brand, limited_as_form])]
aliases = {"limited": "ltd"}  # applied to confirmed form tokens only

registry = [
    RegistryEntry("R1", "Nova Nova Ltd", [2]),
    RegistryEntry("R2", "Nova Nova Limited Ltd", [3]),
]
rows = [RosterRow("S17", "E_NOVA", "tpl", "Nova Nova Limited")]

result = reconcile(rows, registry, templates, aliases)
for decision in result.decisions:
    if decision.status == WRITE:
        print(decision.row_id, "->", decision.reg_id)
    else:
        # Every possible registration is listed with its own satisfiable
        # evidence: reading, rows, and the exact brand/form spans.
        print(decision.row_id, [d.reg_id for d in decision.destinations])
```

Decisions are `write`, `review` (several possible registrations remain) or
`blocked` (no interpretation satisfies the constraints); blocked rows carry the
specific constraint clashes. Results are independent of row submission order, and
unconnected records are still written when another component blocks. This module
uses only the standard library and is importable even when the native
dependencies required for fingerprint generation are unavailable.

## See also

* [Clustering in Depth](https://github.com/OpenRefine/OpenRefine/wiki/Clustering-In-Depth), part of the OpenRefine documentation discussing how to create collisions in data clustering.
* [probablepeople](https://github.com/datamade/probablepeople), parser for western names made by the brilliant folks at datamade.us.
* The study [Developing a Legal Form Classification and Extraction Approach For Company Entity Matching](https://www.tib-op.org/ojs/index.php/bis/article/view/44) by Kruse et al. (2021) investigates four approaches for identifying and classifying legal forms in company names.
* List of Legal Forms from [AnaCredit dataset](https://www.ecb.europa.eu/stats/ecb_statistics/anacredit/html/index.en.html) by ECB (one of the Annexes).
* [Transformer-based Entity Legal Form Classification](https://arxiv.org/pdf/2310.12766) by Arimond et al. (2023).

