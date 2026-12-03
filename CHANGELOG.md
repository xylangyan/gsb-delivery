# ckanapi Changelog

## Unreleased

* Add ordered application-manifest export (`ckanapi dump datasets --manifest`)
  with per-slot approved id/version bindings for name aliases, durable
  per-slot checkpoints (`--state`), crash/resume that never redirects an
  approved alias to a later same-named dataset, deduplicated shared bodies
  while preserving every slot identity, ordered envelope JSONL with
  response versions and concrete missing-evidence replies. Includes a
  stateful local CKAN stand-in, an end-to-end cut/resume scenario driver
  (`examples/ordered_export_scenario.py`) and tests in
  `ckanapi/tests/test_ordered_export.py` (duplicate delivery, a new
  application explicitly approving D, and the legacy plain dump).

## v4.11 - 2026-03-20

* Fix Reference Assignment in Dump Things [#227](https://github.com/ckan/ckanapi/pull/227)

## v4.10 - 2026-03-13

* Fix Log File Not Working (Requires Bytes Mode) [#224](https://github.com/ckan/ckanapi/pull/224)
* Python 3.14 support, Drop Python 2 support, cleanup [#225](https://github.com/ckan/ckanapi/pull/225)
* Arguments for Dataset Dump Include Private and States [#223](https://github.com/ckan/ckanapi/pull/223)
* Allow to define a timeout to all requests [#226](https://github.com/ckan/ckanapi/pull/226)
