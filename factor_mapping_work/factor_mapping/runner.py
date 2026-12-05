"""Run every narrative scenario against frozen RDS fixtures.

The runner first writes and freezes the short RDS fixtures, then solves
each scenario by reading only the frozen files and the approval table.
Infeasible scenarios are reported with their diagnostic instead of being
treated as crashes.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .model import MappingUnsatisfiableError
from .rds_reader import read_columns, read_factor_column, reconcile
from .report import write_reports
from .scenarios import (
    ALIAS_FEE,
    CHEAP_L2_FEE,
    COL1,
    COL2,
    COL3,
    COL4,
    FIXTURE_DIR,
    SCENARIOS,
    base_approvals,
    blocking_col3_approvals,
    build_fixtures,
    open_col3_approvals,
    unordered_col4_approvals,
)
from .solver import solve_mapping

OUT_DIR = Path(__file__).resolve().parent.parent / "out"


def hash_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_manifest(paths: dict[str, Path]) -> Path:
    manifest = {
        key: {
            "path": str(path.relative_to(FIXTURE_DIR.parent)),
            "sha256": hash_file(path),
        }
        for key, path in sorted(paths.items())
    }
    manifest_path = FIXTURE_DIR / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
    )
    return manifest_path


def verify_manifest(paths: dict[str, Path]) -> None:
    manifest_path = FIXTURE_DIR / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for key, path in sorted(paths.items()):
        expected = manifest[key]["sha256"]
        actual = hash_file(path)
        if expected != actual:
            msg = f"frozen fixture {path.name} changed after freeze"
            raise RuntimeError(msg)


def _solve(slug: str, title: str, paths, approvals):
    columns = read_columns(paths)
    try:
        result = solve_mapping(columns, approvals)
    except MappingUnsatisfiableError as error:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        (OUT_DIR / f"{slug}.txt").write_text(
            f"=== {title} ===\n\nno feasible mapping\nreason: {error}\n",
            encoding="utf-8",
        )
        return None, error
    write_reports(OUT_DIR, slug, title, columns, result)
    return result, None


def main() -> None:
    paths = build_fixtures()
    manifest_path = write_manifest(paths)
    verify_manifest(paths)

    p_col1 = {COL1: paths[f"{COL1}_short"]}
    p_col2 = {COL2: paths[COL2]}
    p_two = {**p_col1, **p_col2}
    p_blocking = {**p_two, COL3: paths[f"{COL3}_blocking"]}
    p_open = {**p_two, COL3: paths[f"{COL3}_open"]}
    p_unordered = {**p_two, COL4: paths[COL4]}

    outcomes: dict[str, dict[str, object]] = {}

    result_a, err_a = _solve(
        "A_free_tiers",
        "A: free m/l merge is cyclic; cheapest full-catalogue resolution",
        p_two,
        base_approvals(),
    )
    free_only_error: str | None = None
    try:
        solve_mapping(
            read_columns(p_two),
            base_approvals(allow_l2=False, allow_m2=False),
        )
    except MappingUnsatisfiableError as error:
        free_only_error = str(error)
    outcomes["A_free_tiers"] = {
        "feasible": result_a is not None,
        "reason": str(err_a) if err_a else None,
        "free_only_feasible": free_only_error is None,
        "free_only_reason": free_only_error,
    }

    result_b, _ = _solve(
        "B_cheap_l2",
        "B: l2 is cheaper than m2, only Large splits to l2",
        p_two,
        base_approvals(l2_fee=CHEAP_L2_FEE, m2_fee=ALIAS_FEE),
    )
    outcomes["B_cheap_l2"] = {
        "feasible": True,
        "total_fee": result_b.total_fee,
        "dictionary": list(result_b.dictionary),
    }

    result_c, _ = _solve(
        "C_large_forced_shared",
        "C: Large and L signed to share l, only Medium can split",
        p_two,
        base_approvals(
            l2_fee=CHEAP_L2_FEE,
            m2_fee=ALIAS_FEE,
            allow_l2=False,
        ),
    )
    outcomes["C_large_forced_shared"] = {
        "feasible": True,
        "total_fee": result_c.total_fee,
        "dictionary": list(result_c.dictionary),
    }

    _, err_d = _solve(
        "D_both_forced_shared",
        "D: Large/L and Medium/M both signed to share items (no solution)",
        p_two,
        base_approvals(allow_l2=False, allow_m2=False),
    )
    outcomes["D_both_forced_shared"] = {
        "feasible": False,
        "reason": str(err_d),
    }

    result_e, _ = _solve(
        "E_unseen_blocks_cheap_split",
        "E: an unseen l2 level in col3 blocks the cheap l2 split",
        p_blocking,
        base_approvals(l2_fee=CHEAP_L2_FEE, m2_fee=ALIAS_FEE)
        + blocking_col3_approvals(),
    )
    outcomes["E_unseen_blocks_cheap_split"] = {
        "feasible": True,
        "total_fee": result_e.total_fee,
        "dictionary": list(result_e.dictionary),
    }

    result_open, _ = _solve(
        "E0_open_unseen",
        "E0: unseen xl that blocks nothing, cheap l2 split retained",
        p_open,
        base_approvals(l2_fee=CHEAP_L2_FEE, m2_fee=ALIAS_FEE)
        + open_col3_approvals(),
    )
    outcomes["E0_open_unseen"] = {
        "feasible": True,
        "total_fee": result_open.total_fee,
        "dictionary": list(result_open.dictionary),
    }

    result_f, _ = _solve(
        "F_unordered_column",
        "F: unordered column reuses display strings without ordering edges",
        p_unordered,
        base_approvals(l2_fee=CHEAP_L2_FEE, m2_fee=ALIAS_FEE)
        + unordered_col4_approvals(),
    )
    outcomes["F_unordered_column"] = {
        "feasible": True,
        "total_fee": result_f.total_fee,
        "dictionary": list(result_f.dictionary),
    }

    long_spec = read_factor_column(paths[f"{COL1}_long"], name=COL1)
    short_spec = read_factor_column(paths[f"{COL1}_short"], name=COL1)
    long_mapping = solve_mapping(
        [long_spec],
        [
            approval
            for approval in base_approvals(l2_fee=CHEAP_L2_FEE)
            if approval.column == COL1
        ],
    )
    short_mapping = solve_mapping(
        [short_spec],
        [
            approval
            for approval in base_approvals(l2_fee=CHEAP_L2_FEE)
            if approval.column == COL1
        ],
    )
    outcomes["long_factor"] = {
        "feasible": True,
        "length": long_spec.length,
        "na_count": long_spec.na_count,
        "same_mapping_as_short": (
            long_mapping.mapping == short_mapping.mapping
        ),
    }

    audits = {
        key: reconcile(path)
        for key, path in sorted(paths.items())
    }
    (OUT_DIR / "reconcile.json").write_text(
        json.dumps(audits, indent=2, sort_keys=True, ensure_ascii=False),
        encoding="utf-8",
    )
    (OUT_DIR / "outcomes.json").write_text(
        json.dumps(
            {
                "scenarios": outcomes,
                "scenario_order": list(SCENARIOS),
                "manifest": str(manifest_path),
            },
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    print(json.dumps(outcomes, indent=2, sort_keys=True, ensure_ascii=False))


if __name__ == "__main__":
    main()
