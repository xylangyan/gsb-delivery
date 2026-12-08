.. _usage-inspection-signatures:

Inspection signature chains (GSB1109-PERSONAL-62336)
=====================================================

The ``leuvenmapmatching.inspection`` subpackage implements the
inspection-vehicle scenario: archived GPS fixes ("定位落档"), gatehouse
receipts ("门房回执" / "签") that bind a gate to an original observation,
and a sequence of incremental supplementary sign-ins ("补签") that
incrementally correct the selected complete route.

The core problem is that receipts for two gates on two repeatedly merging
candidate corridors prove individual visits but do not by themselves prove
one continuous trip.  A later receipt can make a previously lower-scoring
branch the only compliant solution, and two different gate receipts can
compete for the same original observation.

Concepts
--------

* :class:`~leuvenmapmatching.inspection.model.Observation` - immutable
  archived fix with a stable index used by every receipt.
* :class:`~leuvenmapmatching.inspection.model.Gate` - gatehouse with the
  directed edges allowed for a gate visit ("允许门边").
* :class:`~leuvenmapmatching.inspection.model.Receipt` - a signed receipt
  binding ``gate_id`` to ``obs_index``.  ``seq`` is the ingestion order in
  the hash-chained ledger; ``order_seq`` is the field signing order
  ("签收次序"), which may differ for a late back-filled receipt (补签).
* :class:`~leuvenmapmatching.inspection.spatial.InspectionMap` - compact
  directed map (used for a ~100k-edge local map) with a dependency-free
  grid index and exact segment projection.
* :class:`~leuvenmapmatching.inspection.lattice.CandidateLattice` - cached
  candidates with their real projections and native-compatible emission /
  transition scores.
* :func:`~leuvenmapmatching.inspection.solver.solve_viterbi` - exact
  highest-scoring complete path under the observations, per-receipt gate
  edge masks, signing order and the whole-trip score floor.  Transitions
  can be restricted to graph links so the answer is a continuous graph
  route through repeated merges.
* :class:`~leuvenmapmatching.inspection.ledger.ReceiptLedger` - durable
  append-only JSONL store with a sha256 hash chain, chain read-back and
  tamper verification.
* :class:`~leuvenmapmatching.inspection.engine.InspectionEngine` - round
  orchestration, per-round deltas (changed layers, merge-source changes,
  competition detection), per-signature feasibility and delegation to the
  stock ``DistanceMatcher`` when no receipt is active.

Constraints and outputs
-----------------------

For the active receipts the solver compiles one candidate mask per
anchored observation (the intersection of the gate edge sets of all
receipts at that observation).  Two gate receipts on disjoint branch edges
anchored to the same observation produce an empty mask and a
``gate_competition`` violation; the resolver then reports
``status="infeasible"`` and
:func:`~leuvenmapmatching.inspection.solver.feasibility_per_receipt`
answers "which receipts can each be completed on their own".

When a complete compliant path exists it is returned with every selected
step's edge, projection, perpendicular distance, emission/transition and
cumulative score, plus per-receipt gate verification against the gate
positions.  The unconstrained/no-signature call returns the stock native
``DistanceMatcher`` path unchanged.

Running the acceptance scenario
-------------------------------

A deterministic world with **102,842 directed edges**, **5,000
observations**, eight gates and a **20-round** supplementary-receipt
script is provided by
:func:`~leuvenmapmatching.inspection.scenario.build_benchmark_world`.
The scripted arc contains:

1. rounds 1-11: shared merge-gate and south-chain receipts; the native and
   unconstrained matches keep the higher-scoring north source at the early
   merge ``M_E``;
2. round 12: a tail north-gate receipt at the competition anchor switches
   the tail confluence ``M_T`` source from SOUTH to NORTH;
3. round 13: a tail south-gate receipt anchored to the *same* original
   observation creates the two-gate competition; rounds 13-15 are
   infeasible while both competing receipts are individually feasible;
4. round 16: a correction receipt supersedes the mis-stamped north receipt
   and the ``M_T`` source returns to SOUTH;
5. rounds 17-19: south chain and tail-merge receipts;
6. round 20: a late back-filled early-merge south-source receipt
   (field signing order first) makes the previously lower-scoring SOUTH
   branch at ``M_E`` the unique compliant complete chain.

Run the full self-verification (native timing baseline, feasibility,
ledger replay and budgets) with::

    .venv/bin/python verify_inspection.py

The command writes ``verification_report.json`` and per-round evidence to
``output/gsb_verify/`` and exits non-zero if any check fails.  In the
reference environment the 20 correction rounds accumulate ~4 s while one
native full match takes ~10 s (the budget is five full rematches), and the
correction-phase tracemalloc peak is ~25 MiB (budget 128 MiB).

The fast unit/integration tests are in
``tests/test_inspection_chain.py``; the full scenario test is marked
``slow`` and takes ~7 s without the native baseline::

    .venv/bin/python -m pytest tests/test_inspection_chain.py
    .venv/bin/python -m pytest tests/test_inspection_chain.py -m slow

Minimal API usage
-----------------

.. code-block:: python

    from leuvenmapmatching.inspection import (
        build_benchmark_world, InspectionEngine, ReceiptLedger, ScoreConfig)

    world = build_benchmark_world()
    ledger = ReceiptLedger(path="receipts.jsonl", chain_id="trip-1")
    engine = InspectionEngine(
        world.map_con, world.observations, world.gates, ledger=ledger,
        score_config=ScoreConfig(obs_noise=6.0, dist_noise=6.0),
        merge_points=world.merge_points, candidate_radius=80.0)
    engine.prepare(run_native=True)          # cached lattice + native baseline
    for spec in world.round_script:
        report = engine.apply_receipt(
            gate_id=spec["gate_id"], obs_index=spec["obs_index"],
            round_number=spec["round"], receipt_id=spec["receipt_id"],
            order_seq=spec.get("order_seq"), supersedes=spec.get("supersedes"))
    print(engine.verify_ledger())
    for change in (c for r in engine.reports for c in r.merge_source_changes):
        print(change)

Persistence and audit
---------------------

Every receipt is appended immediately as one JSON line with
``prev_hash``/``hash`` sha256 links.  The world (map nodes/edges,
observations, gates, script) is serialised to ``world.json``;
:func:`~leuvenmapmatching.inspection.scenario.load_world` rebuilds it and
the verifier replays the final solution from ``world.json`` plus
``receipts.jsonl`` to prove the stored receipts reproduce the delivered
path.  Previously issued chains can be read back with
:meth:`ReceiptLedger.read_chain` (ingestion order) or
:meth:`ReceiptLedger.read_signing_chain` (field signing order).
