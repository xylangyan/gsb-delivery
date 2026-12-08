# GSB1109-PERSONAL-62309 acceptance

This directory contains the executable acceptance scenario for the page-local
DXF assembly handover task. The implementation under test is
`src/ezdxf/assembly.py`; the group order fix is in
`src/ezdxf/entities/dxfgroups.py`.

## Run

From the repository root, use the project virtual environment:

```bash
.venv/bin/python acceptance/gsb1109_62309/run_acceptance.py --keep \
  --work "$TMPDIR/gsb62309"
```

The script exits with status `0` only when every check passes. It prints one
`[PASS]`/`[FAIL]` line per clause and writes `report.json` (checks, timings and
metrics) into the work directory. The work directory holds the generated
source/target DXF files, the `archive/` archive room (manifests, snapshots,
event log and restored versions) and the 100k-entity performance files.

The fresh-process reopen auditor used by the scenario is
`reopen_audit_cli.py`. It re-parses a DXF from disk, runs `doc.audit()` and
checks every archived page manifest against the reopened document: layout
ownership, ordered group members, exported 340 pointers and reactor back
links, plus a global scan for dangling and cross-page reactors.

```bash
.venv/bin/python acceptance/gsb1109_62309/reopen_audit_cli.py \
  <delivered.dxf> --archive <work>/archive --json
```

The pytest coverage is in
`tests/test_04_dxf_high_level_structs/test_419_assembly_handover.py` and the
group order regression is in
`tests/test_04_dxf_high_level_structs/test_413_dxfgroups.py`.

## Clause mapping

- Same source group fanned out to two target layouts with complete ordered
  membership and page-local links: checks `fan-out alpha/beta keeps all 4
  ordered members`, ownership, forward order and reactor checks.
- Partially overlapping second selection on the same page, one paste per
  source member, independent groups: `overlap delivery copies only the 2 new
  B-only members`, `shared original member is reused exactly once`,
  `shared entity carries reactors to both independent target groups`.
- Existing same-named group and same-appearance entity excluded:
  `pre-existing same-named group keeps its original members and order`,
  `same-appearance look-alike is not part of any handover group`.
- Reopened product recognizes only real page members, order and both link
  directions: `subprocess reopen audit (finished-product)` and the three
  `reopened:` checks.
- Lost-resource page restores to an error-free old version; re-delivery adds
  only the verifiable increment; healthy pages are not rebuilt: phase 5 checks
  `incident file is rejected`, `archive restores an old alpha version
  snapshot`, `subprocess reopen audit (restored-old-version)`,
  `re-delivery adds exactly the two new C members`, and the PAGE_BETA
  handle/order stability checks.
- Performance on a 100,000-entity target: `new traced peak for three small
  assemblies < 64 MiB` (tracemalloc delta after the target is loaded),
  `three consecutive same-page assemblies <= 2x one independent assembly`,
  and `three one-shot same-page handovers read the 100k target once`
  (session cache).

## Public API

- `ezdxf.assembly.AssemblySession.open(target, archive_dir=None)` opens one
  target document once.
- `AssemblySession.assemble(selection, page, ...)` performs one handover and
  returns an `AssembleResult` with member/group bindings and the cumulative
  `HandoverManifest`.
- `ezdxf.assembly.select_source(source, group_names=..., entity_handles=...)`
  builds a `HandoverSelection`.
- `ezdxf.assembly.handover(...)` is the one-call convenience entry point with
  a process-wide target session cache for repeated same-path calls.
- `ezdxf.assembly.HandoverArchive` stores immutable per-page version manifests
  and full DXF snapshots and provides `restore_page(page, version=None)`.
- `ezdxf.assembly.audit_handover_file(path, archive_dir=None)` is the reopen
  audit entry point.
