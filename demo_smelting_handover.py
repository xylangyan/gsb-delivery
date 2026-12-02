#!/usr/bin/env python3
"""题面场景的可运行演示：

场景一  小件两卷，P 跨卷相接 -> P [3,1]、Q []、R [2]，P 首段跨两卷；
场景二  撤掉 P 的相接凭据并声明缺段 -> P 各链 [2]、[1,1] + 缺口；
场景三  NaN 跨界不并（与 NumPy 后端 ak.run_lengths 核对 [2,1,1,1]），
        -0.0/+0.0 跨片照原比较合并；
场景四  底层缓冲带实际前缀的列表切片，前缀不进炉。

运行：.venv/bin/python demo_smelting_handover.py
"""

from __future__ import annotations

import math

import numpy as np

import awkward as ak
from smelting_handover import (
    Gap,
    Handover,
    Link,
    Piece,
    deliver,
    run_lengths_single_array,
)


def show(title: str) -> None:
    print(f"\n=== {title} ===")


def print_segments(name: str, report) -> None:
    print(f"炉 {name}: 链段长 = {report.chain_lengths}")
    for chain in report.chains:
        for segment in chain.segments:
            values = []
            for span in segment.sources:
                values.append(
                    f"{span.coil_id}/{span.piece_id} 片内[{span.local_lo},{span.local_hi})"
                    f" 原炉[{span.origin_lo},{span.origin_hi})"
                )
            value_repr = (
                "NaN"
                if isinstance(segment.value, float) and math.isnan(segment.value)
                else segment.value
            )
            print(
                f"  段 length={segment.length} value={value_repr!r} 来源: {'; '.join(values)}"
            )
    for gap in report.gaps:
        print(
            f"  缺口: {gap.reason}  between {gap.after_piece} -> {gap.before_piece} "
            f"原炉范围 [{gap.origin_start},{gap.origin_stop})"
        )


def scenario_connected() -> None:
    show(
        "场景一：小件第一卷(P=[5,5], 空炉Q=[]) + 第二卷(P=[5,7], R=[7,7])，P 凭交接单相接"
    )
    p1 = Piece("P-1", "第一卷", "P", [5, 5], origin_start=0)
    q = Piece("Q-1", "第一卷", "Q", [], origin_start=0)
    p2 = Piece("P-2", "第二卷", "P", [5, 7], origin_start=2)
    r = Piece("R-2", "第二卷", "R", [7, 7], origin_start=0)

    delivery = deliver(Handover(pieces=[p1, q, p2, r], links=[Link("P-1", "P-2", "P")]))

    print(f"P 段长 = {delivery.lengths('P')}  (期望 [3, 1])")
    print(
        f"Q 段长 = {delivery.lengths('Q')}  (期望 [])  explicit_empty={delivery.report('Q').explicit_empty}"
    )
    print(f"R 段长 = {delivery.lengths('R')}  (期望 [2])")
    print_segments("P", delivery.report("P"))

    oracle = ak.run_lengths(ak.Array([5, 5] + [5, 7])).tolist()
    print(f"原 ak.run_lengths 对 P 实际拼接 [5,5]+[5,7] 核对 = {oracle}")
    assert delivery.lengths("P") == oracle == [3, 1]
    assert delivery.lengths("Q") == [] and delivery.lengths("R") == [2]


def scenario_gap() -> None:
    show("场景二：撤掉 P 两片的相接凭据，声明中间有缺段")
    p1 = Piece("P-1", "第一卷", "P", [5, 5], origin_start=0)
    p2 = Piece("P-2", "第二卷", "P", [5, 7], origin_start=2)
    handover = Handover(
        pieces=[p1, p2],
        gaps=[
            Gap(
                "P",
                after_piece="P-1",
                before_piece="P-2",
                reason="unread_missing_segment",
            )
        ],
    )
    report = deliver(handover).report("P")
    print(f"P 各链接段长 = {report.chain_lengths}  (期望 [[2], [1, 1]])")
    print_segments("P", report)
    assert report.chain_lengths == [[2], [1, 1]]
    assert len(report.gaps) == 1


def scenario_nan_and_zero() -> None:
    show("场景三：P=[5,5,NaN] 接 [NaN,7]；另测 -0.0 / +0.0 分居两片")
    nan = float("nan")
    p1 = Piece("N-1", "卷A", "P", [5, 5, nan], origin_start=0)
    p2 = Piece("N-2", "卷B", "P", [nan, 7], origin_start=3)
    delivery = deliver(Handover([p1, p2], links=[Link("N-1", "N-2", "P")]))
    print(f"NaN 跨片段长 = {delivery.lengths('P')}  (期望 [2, 1, 1, 1])")
    oracle = ak.run_lengths(
        ak.concatenate([ak.Array([5, 5, nan]), ak.Array([nan, 7])])
    ).tolist()
    print(f"NumPy 后端原 ak.run_lengths 实际拼接核对 = {oracle}")
    assert delivery.lengths("P") == oracle == [2, 1, 1, 1]

    z1 = Piece("Z-1", "卷A", "Z", [1, -0.0], origin_start=0)
    z2 = Piece("Z-2", "卷B", "Z", [0.0, 2], origin_start=2)
    z_delivery = deliver(Handover([z1, z2], links=[Link("Z-1", "Z-2", "Z")]))
    print(f"-0.0/+0.0 跨片段长 = {z_delivery.lengths('Z')}  (期望 [1, 2, 1])")
    z_oracle = ak.run_lengths(ak.Array([1, -0.0, 0.0, 2])).tolist()
    print(f"原比较核对 ak.run_lengths([1,-0.0,+0.0,2]) = {z_oracle}")
    assert z_delivery.lengths("Z") == z_oracle == [1, 2, 1]


def scenario_prefix_buffer() -> None:
    show("场景四：片段是底层缓冲带实际前缀的列表切片 base[1:]")
    base = np.array([99.0, 5.0, 5.0, 7.0])
    view = base[1:]
    print(
        f"base = {base.tolist()}，切片 view = {view.tolist()}（共享缓冲，前缀 99 在底层）"
    )
    piece = Piece("PFX", "卷X", "P", values=view, origin_start=0)
    delivery = deliver(Handover([piece]))
    print(f"P 段长 = {delivery.lengths('P')}  (期望 [2, 1]，前缀不进炉)")
    assert delivery.lengths("P") == [2, 1]

    show("附：旧单数组入口照旧")
    ragged = ak.Array([[5, 5], [], [5, 7], [7, 7]])
    print(
        f"run_lengths_single_array({ragged.tolist()}) = {run_lengths_single_array(ragged).tolist()}"
    )
    assert run_lengths_single_array(ragged).tolist() == [[2], [], [1, 1], [2]]


if __name__ == "__main__":
    scenario_connected()
    scenario_gap()
    scenario_nan_and_zero()
    scenario_prefix_buffer()
    print("\n全部场景断言通过 ✅")
