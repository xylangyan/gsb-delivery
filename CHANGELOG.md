# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Opt-in stable column naming and original-cell receipts via
  `ParseOptions(stable_names=True)`: genuine titles claim their original
  names first, duplicates suffix from `_2` while skipping every reserved or
  assigned name, untitled columns are named `column_N` by absolute Excel
  column index, and columns discovered mid-stream join without disturbing
  names already delivered. Rows come back as `StableRow` dicts with
  per-cell `CellOrigin` receipts, and `TableStream.column_bindings`
  records each name's physical owner.
- `excelplumber.signoff`: versioned delivery contracts for writing several
  source tables to one target — `SourceColumnId` stable identities,
  `Contract` sign-off versions with confirmed bindings and published-name
  audit, and a `DeliveryRegistry` that keeps shipped batches interpretable
  under their original version, retargets unshipped batches on approved
  corrections, and replays late-arriving cells under any approved contract.

## [0.1.0] - 2026-08-17

First release.

### Added

- `parse()` and `iter_tables()` for turning a CSV, TSV, or Excel file into
  typed `TableBlock` objects.
- `chunk()` and `iter_chunks()` for token-budgeted, self-describing chunks
  with provenance metadata.
- Reader layer with content-first format sniffing: CSV, TSV, and a two-pass
  XLSX reader that streams values while still resolving merged ranges and
  hidden rows, columns, and sheets.
- Structure detection: multi-table boundaries, multi-row header flattening,
  title rows, trailing summary rows, and ragged rows.
- Type profiling and normalization: locale-aware numbers, currency and unit
  hoisting, percentages, Excel serial dates, and mixed-type columns with
  per-cell warnings instead of silent coercion.
- Typed error hierarchy, configurable row, cell, and timeout caps, and stable
  `WarningCode` values for every guess the parser makes.
- `excelplumber parse` and `excelplumber inspect` command line entry points.
- Registries for readers, normalizers, and chunk serializers, plus an
  `excelplumber.readers` entry-point group for out-of-tree formats.
