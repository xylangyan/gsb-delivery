# 双清册借阅批准 / Two-manifest loan clearance

This solution models the literature library's clearance problem on top of
the bundled **pycountry** language database, using its *exact field* API
only.

## Domain mapping

| Business concept | pycountry / engine concept |
|---|---|
| 旧检索台 (old retrieval desk) | `OLD_DESK`, queries only the `alpha_2` field |
| 数字仓 (digital warehouse) | `NEW_DESK`, queries `alpha_3` and `bibliographic` |
| 原批准卡 (approval card) | `Card`, signed on exactly one exact field |
| 目录原卡 (catalog original card) | `Card(origin="catalog_original")` with a per-book quota |
| 一本书 (a book request) | `Book`, pinned to one record and its original precise attribute |
| 宏语言替代 (macrolanguage substitute) | authorized `zho` leg covering a precise `cmn` book |
| 清册 (manifest) | `ManifestEntry`, one row per book per desk |

## Identification rule (the core constraint)

A card is resolved only through `pycountry.languages.get(field=value)`,
i.e. an **exact indexed field lookup** (`clearance.engine.exact_record`).
The fuzzy `pycountry.languages.lookup(...)` is never used to validate a
card.

This matters because `de` / `deu` / `ger` are three official fields of
the *same* record (`deu`), but `ger` is **not** a valid `alpha_3`
value:

* `get(alpha_3="ger")` returns `None` -> the card is invalid.
* `lookup("ger")` returns the `deu` record -> it would wrongly promote
  the unsupported value. The engine forbids this path.

Desk acceptance is based on the **resolved record**, not the signed
field. A `bibliographic=ger` card therefore reaches the alpha_2-only old
desk because the underlying `deu` record carries `alpha_2=de`. A direct
`alpha_3=cmn` card cannot reach the old desk because the `cmn` record
has no `alpha_2` field at all.

## Authorization rules implemented

* **Same original card on both manifests.** A book's two desk legs share
  one `card_id`; `audit.verify_same_card_both_manifests` re-checks it.
* **Catalog card quota.** Each card lends to at most `quota` distinct
  books; the verifier counts distinct books, not desk legs.
* **Macrolanguage substitution** is allowed only when the card carries
  explicit `macro_allowed=True` **and** the work order declares the edge
  (`macro_edges={"zho": {"cmn"}}`). A generic `zho` card without that
  authorization is never misused, and the book's precise language
  (`alpha_3=cmn`) is preserved on every row.
* **Requester eligibility.** A card lists who may draw it; 乙's only
  drawable card is the shared `ger` card, while 甲 also has the macro
  candidate.

## Optimization objectives

`WorkOrder.solve` enumerates the complete set of feasible *batch*
solutions (respecting every quota), then orders them by:

1. maximize delivered books (`-delivered`), then
2. minimize macrolanguage substitutions (`macro`).

A deterministic, documented tie-break protects the most constrained
requester first. The greedy per-book "most direct card" choice is shown
in a test to fail (it consumes the single `ger` quota on 甲 and leaves 乙
unable to deliver); the batch optimum gives the scarce card to 乙.

Equal-cost optima are reported as book->card witnesses
(`optimal_cost_witnesses`); the engine counts whole batch solutions
rather than enumerating every per-book card combination.

## Countable small sample (小样)

`clearance/scenario.py` defines three books and five cards:

* `G_JIA` (deu, original `alpha_2=de`) and `G_YI` (deu, original
  `alpha_3=deu`) — same record, different official fields.
* `M_JIA` (cmn, original `alpha_3=cmn`) — needs an authorized `zho`
  macro card to reach both desks.
* `C_GER` — catalog original, `bibliographic=ger`, quota 1, both desks.
* `C_ZHO_AUTHORIZED` — `alpha_2=zh`, macro-authorized, edge to `cmn`.
* `C_ZHO_GENERIC` — `zho` only, no macro authorization (must not be
  misused).
* `C_CMN_DIRECT` — direct `cmn`, blocked from the old desk.
* `C_BAD_ALPHA3_GER` — `alpha_3=ger`, fails exact validation.

Three runs are produced by `clearance/report.py` into `reports/`:

| run | delivered | macro substitutions | note |
|---|---|---|---|
| `baseline` | 2 / 3 | 1 | `ger` card goes to 乙; 甲's German book is quota-blocked |
| `reissued` | 3 / 3 | 1 | one supplementary `ger` card is issued |
| `revoked` | 1 / 3 | 0 | the macro card's quota is revoked; no unauthorized macro leg |

## Independent verifiability

`clearance/audit.py` re-validates plain dict manifests through exact
field lookups only, so a persisted JSON manifest can be audited without
the live `WorkOrder`. It checks book identity, card exact-field
validity, desk field licensing, same-card agreement across manifests,
quotas, declared macro edges, and preservation of the original precise
language. After the supplementary issuance and the quota revocation, the
old baseline manifest still verifies against its own old quota snapshot
while each new run verifies against its own snapshot
(`reports/cross_run_verification.json`).

## Files

* `src/clearance/engine.py` — exact-field resolution, desks, cards,
  books, batch optimizer, manifest builder.
* `src/clearance/audit.py` — independent re-verification helpers.
* `src/clearance/scenario.py` — the countable small sample.
* `src/clearance/report.py` — emits the three runs and the markdown
  report.
* `tests/test_clearance.py` — 24 behavior tests.
* `reports/` — generated manifests (`*.json`) and
  `clearance_report.md`.

## Running

```bash
.venv/bin/python -m clearance.report        # regenerate reports/
.venv/bin/pytest tests/test_clearance.py -o addopts="" -q
.venv/bin/pytest -q                          # full repo suite + coverage
```
