# encoding: utf-8
"""
Tests for leuvenmapmatching.inspection (GSB1109-PERSONAL-62336).

The fast tests build a small two-branch merge world and exercise the
constrained Viterbi solver, hash-chained receipt ledger, competition
diagnostics and native no-signature delegation.  The full 100k-edge /
5000-observation / 20-round acceptance scenario is covered by
``test_full_benchmark_20_round_scenario`` (and by
``verify_inspection.py`` which additionally checks the native timing and
memory budgets).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from leuvenmapmatching.inspection.model import Gate, Observation, Receipt
from leuvenmapmatching.inspection.ledger import ReceiptLedger, canonical_hash, GENESIS_HASH
from leuvenmapmatching.inspection.scenario import (
    build_benchmark_world, resample_equal_arc,
)
from leuvenmapmatching.inspection.spatial import InspectionMap
from leuvenmapmatching.inspection.scoring import ScoreConfig
from leuvenmapmatching.inspection.lattice import build_lattice, compile_constraints
from leuvenmapmatching.inspection.solver import solve_viterbi, feasibility_per_receipt
from leuvenmapmatching.inspection.engine import InspectionEngine


def build_tiny_world(tmp_path: Path):
    """A small map with two branches converging at merge node M=(400,0)."""
    map_con = InspectionMap(name="tiny", cell_size=20.0)
    nodes = {
        "S": (0.0, 0.0), "F": (100.0, 0.0),
        "N1": (200.0, 40.0), "N2": (300.0, 40.0), "M": (400.0, 0.0), "E": (500.0, 0.0),
        "S1": (200.0, -40.0), "S2": (300.0, -40.0),
    }
    ids = {}
    for label, (x, y) in nodes.items():
        ids[label] = len(map_con.node_xy)
        map_con.add_node(ids[label], x, y)
    pairs = [("S", "F"), ("F", "N1"), ("N1", "N2"), ("N2", "M"),
             ("F", "S1"), ("S1", "S2"), ("S2", "M"), ("M", "E")]
    edge_of = {}
    for a, b in pairs:
        fwd, rev = map_con.add_bidirectional(ids[a], ids[b])
        edge_of[(a, b)] = fwd
        edge_of[(b, a)] = rev

    south_route = [(0.0, 0.0), (100.0, 0.0), (200.0, -40.0), (300.0, -40.0),
                   (400.0, 0.0), (500.0, 0.0)]
    points = resample_equal_arc(south_route, 61)
    observations = [Observation(index=i, x=x, y=y, timestamp=float(i))
                    for i, (x, y) in enumerate(points)]

    n_last = edge_of[("N2", "M")]
    s_last = edge_of[("S2", "M")]
    n_edge = map_con.edges[n_last]
    s_edge = map_con.edges[s_last]
    gates = [
        Gate(gate_id="G_N", name="north-gate",
             x=(n_edge.x1 + n_edge.x2) / 2, y=(n_edge.y1 + n_edge.y2) / 2,
             allowed_edges=(n_last,), radius=40.0),
        Gate(gate_id="G_S", name="south-gate",
             x=(s_edge.x1 + s_edge.x2) / 2, y=(s_edge.y1 + s_edge.y2) / 2,
             allowed_edges=(s_last,), radius=40.0),
    ]
    merge_points = [{
        "merge_id": "M_MAIN", "node": ids["M"],
        "branch_edges": {n_last: "NORTH", s_last: "SOUTH"},
    }]
    # Observation nearest the merge approach (x ~= 390).
    anchor = min(range(len(observations)), key=lambda i: abs(observations[i].x - 390.0))
    return map_con, observations, gates, merge_points, anchor, ids


def test_grid_index_and_projection():
    map_con = InspectionMap(name="p", cell_size=10.0)
    map_con.add_node(0, 0.0, 0.0)
    map_con.add_node(1, 100.0, 0.0)
    eid = map_con.add_edge(0, 1)
    near = map_con.nearby_edges(50.0, 5.0, radius=10.0)
    assert len(near) == 1
    dist, edge_id, qx, qy, tau = near[0]
    assert edge_id == eid
    assert abs(dist - 5.0) < 1e-6
    assert abs(qx - 50.0) < 1e-6 and abs(qy) < 1e-6
    assert 0.0 <= tau <= 1.0


def test_ledger_hash_chain_and_signing_readback(tmp_path):
    path = tmp_path / "receipts.jsonl"
    ledger = ReceiptLedger(path=path, chain_id="C1")
    r1 = ledger.append(gate_id="G1", obs_index=10, round=1, issued_at="t1",
                        receipt_id="R-0001", order_seq=2)
    r2 = ledger.append(gate_id="G2", obs_index=20, round=2, issued_at="t2",
                        receipt_id="R-0002", order_seq=1)
    assert r1.prev_hash == GENESIS_HASH
    assert r2.prev_hash == r1.hash
    verification = ledger.verify()
    assert verification.ok and verification.receipts_checked == 2
    # Durable reload.
    reloaded = ReceiptLedger.from_jsonl(path, chain_id="C1")
    assert reloaded.verify().ok
    signing = reloaded.read_signing_chain()
    assert [r.receipt_id for r in signing] == ["R-0002", "R-0001"]
    ingestion = reloaded.read_chain()
    assert [r.receipt_id for r in ingestion] == ["R-0001", "R-0002"]
    # Tamper detection: corrupt one stored line.
    lines = path.read_text(encoding="utf-8").splitlines()
    bad = json.loads(lines[0])
    bad["gate_id"] = "TAMPERED"
    lines[0] = json.dumps(bad, ensure_ascii=False)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tampered = ReceiptLedger.from_jsonl(path, chain_id="C1")
    assert not tampered.verify().ok


def test_vectorized_and_scalar_transition_scores_match():
    map_con, observations, gates, merge_points, anchor, ids = build_tiny_world(Path("/tmp"))
    config = ScoreConfig(6.0, 6.0)
    lattice = build_lattice(map_con, observations, config, candidate_radius=120.0)
    from leuvenmapmatching.inspection.solver import transition_matrix
    max_diff = 0.0
    for t in (1, 10, anchor, len(observations) - 1):
        matrix = transition_matrix(lattice, t)
        for i, prev in enumerate(lattice.layers[t - 1]):
            for j, cur in enumerate(lattice.layers[t]):
                scalar, _, _ = config.transition_logprob(
                    map_con, prev, cur, observations[t - 1], observations[t])
                max_diff = max(max_diff, abs(scalar - float(matrix[i, j])))
    assert max_diff < 1e-8


def test_competition_infeasible_and_each_receipt_feasible(tmp_path):
    map_con, observations, gates, merge_points, anchor, ids = build_tiny_world(tmp_path)
    ledger = ReceiptLedger(path=tmp_path / "r.jsonl", chain_id="TINY")
    engine = InspectionEngine(
        map_con, observations, gates, ledger=ledger,
        score_config=ScoreConfig(6.0, 6.0), merge_points=merge_points,
        candidate_radius=120.0)
    engine.prepare(run_native=False)

    base = engine.resolve([])
    assert base.status == "optimal"
    assert base.merge_sources["M_MAIN"]["source_branch"] == "SOUTH"

    report_n = engine.apply_receipt("G_N", anchor, round_number=1,
                                   receipt_id="R-N", order_seq=1)
    assert report_n.solution.status == "optimal"
    assert report_n.solution.merge_sources["M_MAIN"]["source_branch"] == "NORTH"
    assert report_n.solution.receipt_checks[0]["satisfied"]

    # Two different gate receipts compete for the SAME original observation.
    report_s = engine.apply_receipt("G_S", anchor, round_number=2,
                                   receipt_id="R-S", order_seq=2)
    assert report_s.solution.status == "infeasible"
    assert report_s.competition is not None
    assert set(report_s.competition["gate_ids"]) == {"G_N", "G_S"}
    assert any(v.kind == "gate_competition" for v in report_s.solution.violations)

    feasibility = engine.feasibility_report([
        ledger.get("R-N"), ledger.get("R-S")])
    by_id = {item.receipt_id: item for item in feasibility}
    assert by_id["R-N"].feasible_alone
    assert by_id["R-S"].feasible_alone

    # A later correction supersedes the north stamp; the south chain becomes
    # the unique compliant complete path again.
    report_fix = engine.apply_receipt(
        "G_S", anchor + 2, round_number=3, receipt_id="R-FIX",
        order_seq=3, supersedes="R-N")
    assert report_fix.solution.status == "optimal"
    assert report_fix.solution.merge_sources["M_MAIN"]["source_branch"] == "SOUTH"
    active = ledger.active_receipts()
    assert {r.receipt_id for r in active} == {"R-S", "R-FIX"}
    assert ledger.verify().ok


def test_no_signature_call_delegates_to_native_matcher(tmp_path):
    map_con, observations, gates, merge_points, anchor, ids = build_tiny_world(tmp_path)
    ledger = ReceiptLedger(chain_id="TINY")
    engine = InspectionEngine(
        map_con, observations, gates, ledger=ledger,
        score_config=ScoreConfig(6.0, 6.0), merge_points=merge_points,
        candidate_radius=120.0)
    engine.prepare(run_native=True)
    assert engine.native_result["completed"]
    answer = engine.resolve(receipts=[])
    assert answer is engine.native_solution
    assert answer.status == "optimal"
    assert len(answer.steps) == len(observations)


@pytest.mark.slow
def test_full_benchmark_20_round_scenario():
    world = build_benchmark_world()
    assert world.map_con.stats()["directed_edges"] >= 100_000
    assert len(world.observations) == 5000
    ledger = ReceiptLedger(chain_id="GSB-TEST")
    engine = InspectionEngine(
        world.map_con, world.observations, world.gates, ledger=ledger,
        score_config=ScoreConfig(6.0, 6.0), merge_points=world.merge_points,
        candidate_radius=80.0)
    engine.prepare(run_native=False)
    reports = engine.run_script(world.round_script,
                                check_feasibility_when_infeasible=False)
    assert len(reports) == 20
    deltas = [(c["merge_id"], c["round"], c["before_branch"], c["after_branch"])
              for report in reports for c in report.merge_source_changes]
    assert ("M_T", 12, "SOUTH", "NORTH") in deltas
    assert ("M_T", 16, "NORTH", "SOUTH") in deltas
    assert ("M_E", 20, "NORTH", "SOUTH") in deltas
    r13 = reports[12]
    assert r13.solution.status == "infeasible" and r13.competition is not None
    feasibility = engine.feasibility_report(ledger.up_to_round(13))
    by_id = {item.receipt_id: item for item in feasibility}
    assert by_id["R-0012"].feasible_alone
    assert by_id["R-0013"].feasible_alone
    final = reports[-1].solution
    assert final.status == "optimal"
    assert len(final.steps) == 5000
    assert sum(r.round_seconds for r in reports) < 60.0
    assert ledger.verify().ok
