# Versioned offline claim registry for shipment stations

This package answers *which country and subordinate region a shipment station
belongs to* when the only clue is a local-language name, and the answer has to
hold for the catalogue that was authoritative on a document's signature date.

It is deliberately separate from the bundled `pycountry` library: it never
mutates library state and keeps each catalogue version isolated. All matching
reuses pycountry's own rules (accent folding, case insensitivity and
`;`-separated alternative names) and every answer is cross-checked against the
real pycountry database loader pointed at the offline archives.

## Why versioning is needed

Two real properties of the bundled ISO data make a single catalogue unsafe:

1. **The same local name exists in several countries.** `Nord` is a region in
   Burkina Faso (`BF-10`) and Haiti (`HT-ND`) and a department in France
   (`FR-59`). A bare name is therefore ambiguous; the country and an allowed
   ancestor must *both* be true in the selected version.
2. **Codes are reused and parents change.**
   - `FR-59` (Nord) was parented to `Nord-Pas-de-Calais` (`FR-NOP`) until the
     2016 French region merger; it now sits under `Hauts-de-France` (`FR-HDF`).
   - The alpha-2 `BQ` was retired in 1979 as *British Antarctic Territory*
     (3166-3 `BQAQ`) and later reassigned to *Bonaire, Sint Eustatius and
     Saba*. The Caribbean municipalities appear as `BQ-BO/SA/SE` *and*, while
     tied to the Netherlands, as `NL-BQ1/2/3`.

## The two offline catalogues

`build_archives.py` derives two dated snapshots from the bundled databases
(no network access):

| Version      | Origin                                                        |
|--------------|---------------------------------------------------------------|
| `2025-01-15` | Bundled iso-codes v4.20.1 data, unchanged.                    |
| `2015-06-01` | Derived pre-2016 catalogue (reverses the merger and BQ reuse). |

The derivation manifest `archives/manifest_versions.json` records every
removed/added/reparented row with its reason and per-file SHA-256 hashes.
Rebuilding is deterministic:

```
python build_archives.py
```

## Inputs (signed, version-pinned)

Everything a decision depends on lives in `manifests/`:

- `documents.json` — each business material's catalogue date, language and
  permitted ancestor territory (set by the signature, not the data).
- `attestations.json` — the three signed attestations: the region's old label
  (`ATT-LABEL-01`), its new ancestor (`ATT-ANCESTOR-02`) and the fact that the
  station is one continuing entity (`ATT-ENTITY-03`).
- `permits.json` — the real change permit authorising cross-version identity,
  plus the explicit rule that reused codes (`BQ`, `CS`) are not identities.
- `claims.json` — established/pending warehouse claims.

Each attestation field is queryable on its own; only jointly do they constrain
the ancestor, and some joint pairings are invalid in a given catalogue.

## Decision rules

- **Exact** — one region whose country and permitted ancestor coexist in the
  document's catalogue.
- **Multiple provable candidates** — several region/country pairs that all
  genuinely coexist in that catalogue (e.g. `Bonaire` → `BQ-BO`/`NL-BQ1`).
- **No relation** — either the object is absent in this catalogue (the report
  states where it really lives in another version) or it exists but the
  country/ancestor combination no longer holds (`not_ancestor`).
- **Cross-version continuity** requires a change permit *and* a same-entity
  attestation. Two historical objects that merely share a code are never
  merged.
- A standalone old document is always answered from its own catalogue even
  when a permit exists.

## Read-back

`registry.readback(station, language)` recovers, from a warehoused claim, the
original type code (`type`) and the actual translated label that applied on
the claim's catalogue date, together with its country and ancestor chain.

## Run it

```
python run_report.py          # readable summary
python run_report.py --json   # full machine-readable report
pytest shipment_claim/tests/ -o addopts=""
```

The reconciliation section loads each archive through
`pycountry.db.Database` and confirms the engine's counts, exact name-match
sets, names, types, parents and local labels match pycountry field-for-field.
