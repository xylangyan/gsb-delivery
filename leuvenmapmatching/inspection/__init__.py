# encoding: utf-8
"""
leuvenmapmatching.inspection
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Inspection-vehicle signature-chain map matching.

This subpackage adds the constrained, incrementally-correctable matching
layer described in the GSB1109 PERSONAL-62336 task brief on top of the
native Leuven Map Matching HMM:

* :class:`~leuvenmapmatching.inspection.model.Observation` /
  :class:`~leuvenmapmatching.inspection.model.Gate` /
  :class:`~leuvenmapmatching.inspection.model.Receipt` - archived
  observations, gate edges and hash-chained gate receipts (签).
* :class:`~leuvenmapmatching.inspection.spatial.InspectionMap` - compact
  ~100k-edge directed map with a dependency-free grid index.
* :class:`~leuvenmapmatching.inspection.lattice.CandidateLattice` - cached
  candidates, projections and native-compatible scores.
* :func:`~leuvenmapmatching.inspection.solver.solve_viterbi` - exact
  highest-scoring complete path under observations / allowed gate edges /
  signing order / whole-trip score floor, plus per-signature feasibility.
* :class:`~leuvenmapmatching.inspection.ledger.ReceiptLedger` - durable
  append-only hash-chained receipt store with chain read-back.
* :class:`~leuvenmapmatching.inspection.engine.InspectionEngine` - round
  orchestration, incremental correction deltas and native no-signature
  delegation.
* :func:`~leuvenmapmatching.inspection.scenario.build_benchmark_world` -
  deterministic 100k-edge / 5000-observation / 20-round verification world
  including the tail-sign merge-source change and the two-gate competition.
"""

from .model import (Candidate, Gate, Observation, PathSolution, PathStep,
                    Receipt, RoundReport, SignatureFeasibility,
                    ConstraintViolation)
from .spatial import InspectionMap, Edge, project_point_to_segment
from .scoring import ScoreConfig
from .lattice import CandidateLattice, ConstraintSet, build_lattice, compile_constraints
from .ledger import ReceiptLedger, ChainVerification, canonical_hash
from .solver import (solve_viterbi, feasibility_per_receipt,
                     analyze_merge_sources, path_edge_diff)
from .native import run_native_match
from .engine import InspectionEngine

__all__ = [
    "Observation", "Gate", "Receipt", "Candidate", "PathStep", "PathSolution",
    "RoundReport", "SignatureFeasibility", "ConstraintViolation",
    "InspectionMap", "Edge", "project_point_to_segment",
    "ScoreConfig", "CandidateLattice", "ConstraintSet", "build_lattice",
    "compile_constraints", "ReceiptLedger", "ChainVerification",
    "canonical_hash", "solve_viterbi", "feasibility_per_receipt",
    "analyze_merge_sources", "path_edge_diff", "run_native_match",
    "InspectionEngine",
]
