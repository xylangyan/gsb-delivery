#!/usr/bin/env python
"""Original-map slope-window occlusion sign-off for the survey sample.

Runs the local small floor plan (``examples/data/survey_small_map.json``):

* version ``original``      -> A (rectangle [2,3]x[0,1]) + B ([4,5]x[-1,3]),
                               approved slope window [-1, 1];
* version ``approved_without_A`` -> only B, the other approved contour version.

It prints the exact archival tables and re-checks every representative slope
and every open/closed boundary with real ray/edge intersection.  With
``--write PATH`` the combined JSON evidence record is written to PATH.

Usage (from the repository root)::

    .venv/bin/python examples/4_occlusion_signoff.py
    .venv/bin/python examples/4_occlusion_signoff.py --write /tmp/signoff.json
"""
from __future__ import print_function

import argparse
import json
import sys
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pyvisgraph as vg  # noqa: E402
from pyvisgraph.occlusion import build_occlusion_table  # noqa: E402

DATA_FILE = Path(__file__).resolve().parent / "data" / "survey_small_map.json"


def load_version(data, version_name):
    version = data["versions"][version_name]
    polygons = [[vg.Point(x, y) for x, y in polygon]
               for polygon in version["polygons"]]
    return version, polygons


def check(condition, message):
    if not condition:
        raise AssertionError("核签复核失败: " + message)
    print("  PASS -", message)


def verify_original(table):
    """Encode every numeric claim from the task statement."""
    print("\n[复核] 原图版本（A+B，窗口 [-1,1]）逐射线真实几何核对")

    def keys(m):
        return tuple(sorted(c.key for c in table.first_at(Fraction(m))))

    # Maximal archival segments with exact open/closed semantics.
    summary = [(r.slope_notation(), r.status, r.contour_name, r.edge_id,
                r.lo_closed, r.hi_closed) for r in table.ranges]
    expected = [
        ("[-1, -1/4)", "clear", None, None, True, False),
        ("[-1/4, 0)", "occluded", "B", 3, True, False),
        ("[0, 1/2]", "occluded", "A", 3, True, True),
        ("(1/2, 3/4]", "occluded", "B", 3, False, True),
        ("(3/4, 1]", "clear", None, None, False, True),
    ]
    check(summary == expected, "归档段开闭与首触边: %s" % summary)

    # All closed / open boundaries and representative interior rays.
    check(table.verdict_at("-1").blocked is False, "m=-1 无障碍（窗口下端含）")
    check(keys("-1/4") == ((1, 0), (1, 3)),
          "m=-1/4 先触 B 左下角 (4,-1)，B.bottom#0 + B.left#3 双证")
    v = table.verdict_at("-1/4")
    check(v.first_t == Fraction(4) and v.first[0].point.pair() == (Fraction(4), Fraction(-1)),
          "m=-1/4 首次接触点恰为 (4,-1)，t_x=4")
    check(keys("-1/5") == ((1, 3),), "m=-1/5 首触仍是 B.left#3 边内 (4,-4/5)")
    check(keys("0") == ((0, 0), (0, 3)),
          "m=0 沿 A 底边入射，先触 A 左下角 (2,0)，A.bottom#0（沿边）+ A.left#3 双证")
    check(any(c.overlapping and c.key == (0, 0) for c in table.verdict_at(0).first),
          "m=0 的 A.bottom#0 标记为沿原边重叠接触")
    check(keys("1/3") == ((0, 3),), "m=1/3 首触 A.left#3 边内 (2,2/3)")
    v = table.verdict_at("1/2")
    check(keys("1/2") == ((0, 2), (0, 3)),
          "m=1/2 先过 A 左上角 (2,1)，用原 A 的 A.top#2 + A.left#3 两条边出证")
    chain = [(c.edge.key, c.t) for c in v.contacts]
    check(((1, 3), Fraction(4)) in chain and ((1, 1), Fraction(5)) in chain,
          "m=1/2 同一射线继续进入 B：B.left#3@t=4 (4,2)、B.right#1@t=5 (5,2.5)")
    check(keys("3/5") == ((1, 3),), "m=3/5 首触 B.left#3 边内 (4,12/5)")
    check(keys("3/4") == ((1, 2), (1, 3)),
          "m=3/4 先触 B 左上角 (4,3)，B.top#2 + B.left#3 双证")
    check(table.verdict_at("1").blocked is False, "m=1 无障碍（窗口上端含）")

    # Representative interior slopes from real intersection.
    reps = {
        "-9/40": ((1, 3), (4, "-9/10")),
        "-1/10": ((1, 3), (4, "-2/5")),
        "1/6": ((0, 3), (2, "1/3")),
        "5/12": ((0, 3), (2, "5/6")),
        "11/20": ((1, 3), (4, "11/5")),
        "27/40": ((1, 3), (4, "27/10")),
    }
    for m, (edge_key, point) in reps.items():
        verdict = table.verdict_at(m)
        first = verdict.first[0]
        expected_point = (Fraction(point[0]), Fraction(point[1]))
        check(first.key == edge_key and first.point.pair() == expected_point,
              "代表斜率 m=%s 真实相交首触 %s 于 %s" % (m, edge_key, expected_point))

    # Dense exact rational grid (denominator 400): full classification.
    for k in range(-400, 401):
        m = Fraction(k, 400)
        verdict = table.verdict_at(m)
        blocked_keys = set(verdict.first_keys) if verdict.blocked else set()
        if 0 <= m <= Fraction(1, 2):
            assert any(cid == 0 for cid in verdict.first_contour_ids), m
        elif Fraction(-1, 4) <= m < 0 or Fraction(1, 2) < m <= Fraction(3, 4):
            assert any(cid == 1 for cid in verdict.first_contour_ids), m
        else:
            assert not verdict.blocked, m
    print("  PASS - 801 个精确有理斜率网格分类与四段结论完全一致（含全部开闭边界）")


def verify_without_a(table):
    print("\n[复核] 另一批准版本（仅 B，窗口 [-1,1]）")
    summary = [(r.slope_notation(), r.status, r.contour_name, r.edge_id,
                r.lo_closed, r.hi_closed) for r in table.ranges]
    expected = [
        ("[-1, -1/4)", "clear", None, None, True, False),
        ("[-1/4, 3/4]", "occluded", "B", 3, True, True),
        ("(3/4, 1]", "clear", None, None, False, True),
    ]
    check(summary == expected, "撤去 A 后 B 的整个 [-1/4,3/4] 成一段可证: %s" % summary)
    check(tuple(sorted(c.key for c in table.first_at("-1/4"))) == ((0, 0), (0, 3)),
          "B 版 m=-1/4 角点双证 B.bottom#0+B.left#3")
    check(tuple(sorted(c.key for c in table.first_at("3/4"))) == ((0, 2), (0, 3)),
          "B 版 m=3/4 角点双证 B.top#2+B.left#3")
    check(table.first_at(0)[0].key == (0, 3)
          and table.first_at(0)[0].point.pair() == (Fraction(4), Fraction(0)),
          "B 版 m=0 首触 B.left#3 于 (4,0)")
    for k in range(-100, 301):
        m = Fraction(k, 400)
        verdict = table.verdict_at(m)
        if Fraction(-1, 4) <= m <= Fraction(3, 4):
            assert verdict.blocked and verdict.first_contour_ids == [0], m
        else:
            assert not verdict.blocked, m
    print("  PASS - 401 个精确有理斜率确认 B 在闭区间 [-1/4,3/4] 全程最先接触")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", default=str(DATA_FILE), help="local map JSON path")
    parser.add_argument("--write", default=None, help="write combined evidence JSON here")
    args = parser.parse_args(argv)

    with open(args.data, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    origin = tuple(data.get("origin", [0, 0]))
    window = tuple(data.get("slope_window", [-1, 1]))

    archive = {"source_map": args.data, "versions": {}}
    tables = {}
    for version_name in ("original", "approved_without_A"):
        version, polygons = load_version(data, version_name)
        table = build_occlusion_table(
            polygons, origin=origin, slope_window=window,
            contour_names=version["contour_names"], validate=True)
        tables[version_name] = table
        archive["versions"][version_name] = table.to_archive()
        print("\n" + "=" * 78)
        print("版本: %s（%s）" % (version_name, version.get("description", "")))
        print("=" * 78)
        print(table.render_text())

    verify_original(tables["original"])
    verify_without_a(tables["approved_without_A"])

    if args.write:
        with open(args.write, "w", encoding="utf-8") as handle:
            json.dump(archive, handle, ensure_ascii=False, indent=2)
        print("\n归档证据已写入: %s" % args.write)

    # The ordinary visibility graph / shortest path API remains available.
    world = vg.VisGraph()
    world.build([[vg.Point(2, 0), vg.Point(3, 0), vg.Point(3, 1), vg.Point(2, 1)],
                 [vg.Point(4, -1), vg.Point(5, -1), vg.Point(5, 3), vg.Point(4, 3)]],
                status=False)
    path = world.shortest_path(vg.Point(0, 0), vg.Point(6, 4))
    print("\n普通可视图/最短路仍可用：(0,0)->(6,4) 路径点数 =", len(path))
    print("\n全部核签复核通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
