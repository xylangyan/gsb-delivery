"""enu_recheck 引擎的工单规则测试。"""

import math

import numpy as np
import pymap3d as pm

from engine import AbsolutePoint, Edge, RecheckEngine, Station
from scenario import STATIONS, TOLERANCE, build_graph

R = 6378137.0  # WGS84 长半轴，赤道站原点 ECEF 模


def _run(excluded=frozenset()):
    points, edges = build_graph()
    return RecheckEngine(STATIONS, points, edges, "A", TOLERANCE, excluded).run()


def test_b_east_one_meter_rotates_to_a_down_vector():
    vec_b_east = np.array(pm.enu2ecefv(1, 0, 0, 0.0, 90.0, deg=True))
    e_a = np.array(pm.enu2ecefv(1, 0, 0, 0.0, 0.0, deg=True))
    n_a = np.array(pm.enu2ecefv(0, 1, 0, 0.0, 0.0, deg=True))
    u_a = np.array(pm.enu2ecefv(0, 0, 1, 0.0, 0.0, deg=True))
    in_a = np.array([vec_b_east @ e_a, vec_b_east @ n_a, vec_b_east @ u_a])
    assert np.allclose(in_a, [0.0, 0.0, -1.0], atol=1e-12)


def test_b_absolute_point_is_not_the_increment_point():
    result = _run()
    # B 的绝对 (1,0,0) 带 B 原点：在 A 图层约 (R, 0, -R-1)，距 A 原点 9000 km 级；
    # 若错把 B 东向 1 m 增量当 A 系绝对点，只会落在 A 原点旁 (1,0,0)。
    enu = result.layer_enu["b_abs1"]
    assert np.allclose(enu, [R, 0.0, -R - 1.0], atol=1e-3)
    assert math.dist(enu, (0, 0, 0)) > 9.0e6
    # 增量边旋转后在 A 图层体现为纯 (0,0,-1) 平移（b0 -> b1）
    assert np.allclose(
        result.layer_enu["b1"] - result.layer_enu["b0"], [0, 0, -1], atol=1e-9
    )


def test_orphan_recovered_via_signed_resurvey_reverse_and_downstream():
    result = _run()
    x1 = result.proved["x1"]
    assert any(step.kind == "edge_rev" and step.note == "有签交叉重测"
               for step in x1.trace.steps)
    # 孤点后段 a4/a5 凭补回的 x1 继续可证
    assert "a4" in result.proved and "a5" in result.proved
    assert np.allclose(
        result.layer_enu["a5"] - result.layer_enu["a4"], [0, 1, 0], atol=1e-9
    )


def test_conflicting_component_pending_not_silently_picked():
    result = _run()
    assert set(result.pending) == {"q"}
    conflict = result.conflicts[0]
    assert conflict.node == "q"
    assert abs(conflict.gap - 0.20) < 1e-9
    tickets = [tuple(sorted(c.tickets)) for c in conflict.components]
    assert any("T-SWITCH" in t for t in tickets)
    assert any("T-LOOP" in t for t in tickets)
    # 不相容分量不进几何图层，也不按较早路径擅自选取
    assert "q" not in result.geometry_layer()
    assert "闭合环" in conflict.replay_loop(result_conflicts_edges(result))


def result_conflicts_edges(result):
    _, edges = build_graph()
    return {e.edge_id: e for e in edges}


def test_external_anchored_region_still_published():
    result = _run()
    layer = result.geometry_layer()
    assert "ext" in layer and "ext2" in layer
    assert np.allclose(layer["ext2"] - layer["ext"], [5, 0, 0], atol=1e-9)


def test_drop_conflicting_ticket_resolves_component_keeps_old_evidence():
    first = _run()
    second = _run(frozenset({"T-LOOP"}))
    assert not second.pending and not second.conflicts
    assert np.allclose(second.layer_enu["q"], [3.0, 0.0, -1.0], atol=1e-12)
    # 旧版结果仍保留两条路径证据
    old_tickets = [sorted(c.tickets) for c in first.pending["q"]]
    assert any("T-LOOP" in t for t in old_tickets)
    assert any("T-SWITCH" in t for t in old_tickets)


def test_in_tolerance_multi_source_merges_as_proved():
    stations = {"A": Station("A", 0.0, 0.0)}
    points = [
        AbsolutePoint("p0", "A", (0.0, 0.0, 0.0), "T1"),
        AbsolutePoint("p1_anchor", "A", (1.002, 0.0, 0.0), "T2"),
    ]
    edges = [Edge("e", "p0", "p1_anchor", "A", (1.0, 0.0, 0.0), "T3")]
    result = RecheckEngine(stations, points, edges, "A", tolerance=0.05).run()
    # 1.000 vs 1.002，落差 2 mm 在 5 cm 容差内，合并为已证实
    assert "p1_anchor" in result.proved
    assert not result.conflicts


def test_station_basis_cached_across_ticket_change():
    stations = {"A": Station("A", 0.0, 0.0), "B": Station("B", 0.0, 90.0)}
    basis_before = stations["B"].enu_basis()
    _run(frozenset({"T-LOOP"}))
    assert stations["B"].enu_basis() is basis_before
