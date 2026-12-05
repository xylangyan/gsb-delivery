# Cross-collection CQL2 combination fixtures

One CQL2-JSON filter is fanned out to several STAC collections. The fixtures and
the engine in `tests/cql2_combos/` prove that every predicate is legal under each
collection's archived Queryables, every signed segment is reachable, and every
cross combination that is only valid in isolation is excluded.

## Files

- `queryables/provider-a.json`, `provider-b.json`, `provider-c.json` — local
  Queryables stand-ins (draft-07 JSON Schema).
- `work_order.json` — the approved finite value tables, approved fields, signed
  (must-hit) segment combinations, isolated cross combinations, independent
  narrowing predicates, an infeasible incoming request, and the null/missing rule.
- `itemsearch-requests.json` — generated, concrete ItemSearch POST bodies plus the
  verification report and quarantine output. Re-generate with:

  ```bash
  .venv/bin/python - <<'PY'
  from pathlib import Path
  import json
  from tests.cql2_combos import build_pipeline, build_item_searches, load_work_order

  pipeline = build_pipeline(load_work_order())
  print(json.dumps({g: s.get_parameters() for g, s in
                    build_item_searches(pipeline).items()}, indent=2))
  PY
  ```

## Queryables conventions exercised

- Finite enums (`resolution`, `asset`, `platform`, `processing_level`) and numeric
  intervals (`band_count` 1..13, `eo:cloud_cover` 0..100).
- Required vs optional fields at the top-level `required` array.
- Closed (`provider-a`, `provider-c`) vs open (`provider-b`) schemas via
  `additionalProperties`. An open schema still does not promote an undeclared
  property into a documented queryable.
- Local `$ref` into `$defs` for the shared value tables, plus opaque remote STAC
  core refs (e.g. item `id`).
- Conditional branches as `allOf`/`if`/`then`, including branches selected by the
  value of another field and the opposite branch direction between providers.
- Nullable vs missing: `provider-b.eo:cloud_cover` is `["number","null"]`. An
  explicit JSON null means "not assessed"; an absent property means "not
  reported". They are never collapsed into one CQL2 predicate.

## How the engine verifies

- Collections sharing the same filtered field set are grouped; each group gets one
  shared filter verified against every member. Scoping is done with the
  `collections` request parameter, not a fake `collection` CQL2 property.
- Verification enumerates the **full cartesian value universe**, not just
  schema-legal records: an incoming item can still carry a forbidden pairing, so
  the CQL2 itself must exclude it. For each member the engine asserts the signed
  set is reachable, no isolated cross is matched, and nothing schema-illegal is
  matched.
- Same-field equalities may merge into an `in` list, but every merge is re-verified.
  The naive flat `in`-merge is rejected because it re-adds the cross combinations;
  a clustered `in`-merge guarded by the dependent field is accepted when it stays
  exact. The shortest verified filter wins.
- An infeasible incoming combination is quarantined with the collection, the actual
  properties, and the violated branch, while all other candidates stay
  publishable.

## Interfaces

- Cross-collection publication: real `pystac_client.ItemSearch` POST `/search`
  with `filter-lang=cql2-json` (see `pipeline.build_item_searches`).
- Ordinary single-collection queries keep using `CollectionClient` GET
  `/collections/{id}/items`; this path is unchanged and is covered in
  `tests/test_cql2_combinations.py`.

Run the tests (offline):

```bash
.venv/bin/python -m pytest tests/test_cql2_combinations.py -q \
  -o addopts="--block-network -Werror"
```
