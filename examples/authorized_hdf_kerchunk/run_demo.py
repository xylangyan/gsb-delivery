"""Run the full authorization-aware issuance scenario.

Usage::

    python -m examples.authorized_hdf_kerchunk.run_demo [output_dir]

Produces, under ``output_dir`` (default: ``./authorized_output``):

* ``volumes/`` - the two content-immutable, independently readable HDF5 files;
* ``catalogs/`` - one Kerchunk reference JSON and one decision audit JSON per
  issuance round.

The command then opens every catalog through the standard fsspec
``reference`` filesystem and ``zarr.open_group`` entry points and prints
the link/block verification report.
"""

from __future__ import annotations

import json
import os
import sys

from .scenario import build_all
from .verify import verify_all


def main(output_dir: str | None = None) -> int:
    output_dir = os.path.abspath(
        output_dir or os.path.join(os.getcwd(), "authorized_output")
    )
    volume_v1, volume_v2, results = build_all(output_dir)
    volume_by_label = {spec.label: spec.volume for spec, *_ in results}
    reports = verify_all(results, volume_by_label)

    print(f"volumes:\n  {volume_v1}\n  {volume_v2}\n")
    all_ok = True
    for (spec, catalog, catalog_path, audit_path), report in zip(results, reports):
        print(f"== {spec.label} ==")
        print(f"  catalog: {catalog_path}")
        print(f"  audit:   {audit_path}")
        print(f"  issued:  {catalog.issued_names}")
        for decision in catalog.denied:
            print(f"  denied:  {decision.name} -> {decision.reason}")
        if report.ok:
            print(f"  checks:  {len(report.passed)} passed\n")
        else:
            all_ok = False
            print("  FAILURES:")
            for failure in report.failures:
                print(f"    - {failure}")
            print()

    print("block-reference samples (read via existing Kerchunk/FSSpec entry):")
    for spec, catalog, _, _ in results:
        sample = next(
            (v for v in catalog.refs["refs"].values() if isinstance(v, list)),
            None,
        )
        print(f"  {spec.label}: {sample}")

    print("\nRESULT:", "ALL CHECKS PASSED" if all_ok else "FAILURES PRESENT")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else None))
