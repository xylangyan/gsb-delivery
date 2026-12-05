# Changelog

## Unreleased

- Add `batch_excerpt` for selecting minimum-cost, byte-disjoint original UTF-8
  excerpts for a batch of vouchers, with UTF-8 boundary validation and
  independent per-excerpt normalization checks.
- Add `verify` to recheck selected excerpts against original page bytes through
  both the dedicated and dispatched normalization entry points.

## 18.0.0 - 2026-09-26

- Upgrade to Unicode 18.0.0.
- Drop support for Python 3.8 (requires Python 3.9+).
- Refactor architecture and optimize table loading for better performance.
- Modernize packaging (`pyproject.toml`) and adopt Nox for testing.

## 17.0.0 - 2025-09-28

- Upgrade to Unicode 17.0.0.
- Drop support for Python versions earlier than 3.8.

## 16.0.0 - 2024-09-17

- Upgrade to Unicode 16.0.0.

## 15.1.0 - 2023-11-11

- Upgrade to Unicode 15.1.0.

## 15.0.0 - 2022-10-01

- Upgrade to Unicode 15.0.0.

## 14.0.0 - 2021-10-09

- Upgrade to Unicode 14.0.0.

## 13.0.0 - 2020-05-16

_First release._
