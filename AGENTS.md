# AGENTS.md

This repository is the upstream `leuvenmapmatching` snapshot plus the
GSB1109-PERSONAL-62336 inspection signature-chain feature.

## What was added

- `leuvenmapmatching/inspection/` - the deliverable subsystem:
  - `model.py` - `Observation`, `Gate`, `Receipt`, `Candidate`, `PathStep`,
    `PathSolution`, `RoundReport`, `SignatureFeasibility`.
  - `spatial.py` - `InspectionMap` (compact directed map + dependency-free
    grid index + segment projection; `to_native_map()` bridges to the stock
    `InMemMap`).
  - `scoring.py` - emission/transition log-scores with the same formulas as
    `DistanceMatcher` (`ScoreConfig`).
  - `lattice.py` - cached candidate lattices (`build_lattice` radius search,
    `build_coherent_lattice` graph expansion) and `compile_constraints`
    (per-receipt gate masks, signing order, competition conflicts).
  - `solver.py` - vectorised exact constrained Viterbi
    (`solve_viterbi`, optional graph-link restriction), merge-source
    analysis, path diffing and `feasibility_per_receipt`.
  - `ledger.py` - append-only sha256-hashed JSONL receipt ledger with
    chain read-back (`read_chain` / `read_signing_chain`) and verification.
  - `native.py` - stock `DistanceMatcher` wrapper used for the
    no-signature path and the full-rematch timing baseline.
  - `engine.py` - `InspectionEngine` orchestrating preparation, the 20
    correction rounds, deltas, feasibility and audit.
  - `scenario.py` - deterministic 102,842-edge / 5,000-observation world
    and the 20-round script with the two required events;
    `build_benchmark_world()` / `load_world()`.
  - `verify.py` - `run_verification()` and the `python -m
    leuvenmapmatching.inspection.verify` CLI (also used by the isolated
    memory probe).
- `verify_inspection.py` - one-command acceptance entry point.
- `tests/test_inspection_chain.py` - fast mechanism tests plus the `slow`
  full-scenario test.
- `docs/usage/inspection_signatures.rst` - usage/design documentation.

## How to verify

```bash
.venv/bin/python verify_inspection.py            # full acceptance (~1-2 min)
.venv/bin/python verify_inspection.py --skip-memory-probe   # faster functional
.venv/bin/python -m pytest tests/test_inspection_chain.py    # 6 tests (~7 s)
```

The verifier writes `output/gsb_verify/verification_report.json` and
`output/gsb_verify/rounds/round_XX.json`; `output/` is git-ignored.

## Conventions / constraints

- Python 3.12 in `.venv`; only `numpy`/`scipy`/`pytest` are installed (no
  `rtree`, `matplotlib`, `tqdm`). New code must not import optional deps at
  module import time.
- Coordinates inside the inspection subsystem are local planar metres
  `(x, y)`; the native `InMemMap(use_latlon=False)` convention is `(y, x)`.
- Do not modify the upstream matcher behaviour; the inspection layer builds
  on it and delegates no-signature calls to it.
- Pre-existing repo test issues are environmental (missing `matplotlib`
  blocks collection of 3 test modules; 2 `test_path.py` assertions fail
  under the installed NumPy 2.x). They are unrelated to this feature.
