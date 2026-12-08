# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Merged-anchor-aware, windowed XLSX reads in `excelplumber.window`
  (`WindowReader`, `WindowCell`, `WindowQuery`, `MergeIndex`) with streaming
  XML parsing and compact rectangle indexes: a 200000 x 100 merge is one
  index entry instead of ~20 million coordinate maps, and a tiny deep window
  stays well under the 48 MiB extra-peak budget. Every cell reports its
  physical address, merge-propagated display value, and the anchor that is the
  correction-capable source cell; overlapping merges, missing anchors, and
  stray covered values get stable statuses and `pending_review` flags.
- Old/new handover workbook reconciliation in `excelplumber.reconcile`
  (`reconcile_workbooks`, `resolve_correction`, `Mapping`, `CorrectionPlan`,
  `Position`) classifying `same`, `shifted`, `split`, `overlap`,
  `unmapped`, and `new_only` correspondences with reliable old/new positions
  and pending-review results.
- Safe correction write-back in `excelplumber.corrections`
  (`write_correction`, `apply_mapped_correction`): anchor-targeted XML patch of
  a workbook copy with inline strings, source never modified, and
  `PendingReviewError` for ambiguous mappings.
- Prompt-aligned alias facade `excelplumber.handover`.
- CLI subcommands `window`, `reconcile`, `resolve`, `correct`, and
  `remap-correct` (exit 3 for pending review plans).
- `scripts/acceptance_check.py` and `scripts/memory_probe.py` for the
  native-readback, memory, determinism, reconciliation, and correction
  acceptance contract, plus a 36-test pytest suite with raw-OOXML fixtures
  including a 200000 x 100 hidden-anchor merge and split/overlap/lost cases.

### Changed

- `XlsxReader.rows` now resolves merge origins through `MergeIndex` instead of
  expanding every merged coordinate into a dictionary, removing the O(area)
  memory blow-up on very large merged regions while preserving propagation
  behavior.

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
