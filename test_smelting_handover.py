"""``smelting_handover`` 的验收与对拍测试。

对应题目（GSB1109-PERSONAL-59910）的全部硬性场景：

1. 小件两卷：P 的 [5,5] + 同炉 P 的 [5,7] 凭交接单相接 -> [3,1]，
   已结束空炉 Q=[] -> []，另炉 R=[7,7] -> [2]，P 首段跨两卷；
2. 撤掉 P 的相接凭据并声明中间缺段 -> 分别 [2]、[1,1] 加缺口，不伪称连续；
3. P 换成 [5,5,NaN] 接 [NaN,7]，NumPy 后端原 ak.run_lengths 核为 [2,1,1,1]，
   两份 NaN 打印相同也不跨界并；分居两片的 -0.0/+0.0 照原比较相等；
4. 底层缓冲带实际前缀的列表切片，前缀值不进炉；
5. 短卷按炉实际拼接后与原 ak.run_lengths 随机对拍；
6. 大卷摘要路径（段长+首尾值+范围）与原值路径结果一致，不展开原值；
7. 原来只处理一个数组的入口照旧。
"""

from __future__ import annotations

import math
import random

import numpy as np
import pytest

import awkward as ak
from smelting_handover import (
    Delivery,
    Gap,
    Handover,
    HandoverError,
    Link,
    Piece,
    RunSummary,
    deliver,
    deliver_pieces,
    run_lengths_single_array,
    summarize_piece,
)

# ---------------------------------------------------------------------------
# 场景 1：小件第一卷 / 第二卷，P 跨卷相接，Q 空炉，R 另炉
# ---------------------------------------------------------------------------


def test_connected_two_coils_exact_headline_numbers():
    p1 = Piece("P-卷1", "第一卷", "P", values=[5, 5], origin_start=0)
    q = Piece("Q-卷1", "第一卷", "Q", values=[], origin_start=0)
    p2 = Piece("P-卷2", "第二卷", "P", values=[5, 7], origin_start=2)
    r = Piece("R-卷2", "第二卷", "R", values=[7, 7], origin_start=0)

    delivery = deliver(
        Handover(
            pieces=[p1, q, p2, r],
            links=[Link("P-卷1", "P-卷2", furnace="P")],
        )
    )

    # 题面硬性结果
    assert delivery.lengths("P") == [3, 1]
    assert delivery.chain_lengths("P") == [[3, 1]]
    assert delivery.lengths("Q") == []
    assert delivery.lengths("R") == [2]

    # Q 是“明确的空列表 / 已结束空炉”，不是缺段
    q_report = delivery.report("Q")
    assert q_report.explicit_empty is True
    assert q_report.gaps == ()
    assert q_report.status == "explicit_empty"
    assert q_report.chains[0].segments == ()

    # R 是另炉：尽管 P 续片尾值是 7、R 全是 7，也绝不跨炉相接
    r_segments = delivery.report("R").chains[0].segments
    assert [segment.length for segment in r_segments] == [2]
    assert r_segments[0].sources[0].piece_id == "R-卷2"

    # 原读法核对：把 P 两片按炉实际拼接后，ak.run_lengths 本来就是 [3,1]
    p_concat = ak.Array([5, 5] + [5, 7])
    assert ak.run_lengths(p_concat).to_list() == [3, 1]


def test_p_first_run_physically_spans_both_coils_with_original_intervals():
    p1 = Piece("P-卷1", "第一卷", "P", values=[5, 5], origin_start=0)
    p2 = Piece("P-卷2", "第二卷", "P", values=[5, 7], origin_start=2)
    delivery = deliver(Handover([p1, p2], links=[Link("P-卷1", "P-卷2", "P")]))

    segments = delivery.report("P").chains[0].segments
    assert [segment.length for segment in segments] == [3, 1]

    first, second = segments
    # 第一段长度 3 = 卷1 的 [5,5]（局部 [0,2)，原炉 [0,2)）
    #               + 卷2 首值 5（局部 [0,1)，原炉 [2,3)）
    assert first.length == 3
    assert [
        (s.piece_id, s.coil_id, s.local_lo, s.local_hi, s.origin_lo, s.origin_hi)
        for s in first.sources
    ] == [
        ("P-卷1", "第一卷", 0, 2, 0, 2),
        ("P-卷2", "第二卷", 0, 1, 2, 3),
    ]
    assert sum(span.local_hi - span.local_lo for span in first.sources) == first.length
    assert (
        sum(span.origin_hi - span.origin_lo for span in first.sources) == first.length
    )

    # 第二段（状态 7，长度 1）只来自卷2 的局部区间 [1,2) / 原炉 [3,4)
    assert second.length == 1
    assert second.value == 7
    assert [
        (s.piece_id, s.local_lo, s.local_hi, s.origin_lo, s.origin_hi)
        for s in second.sources
    ] == [
        ("P-卷2", 1, 2, 3, 4),
    ]


def test_same_literal_state_across_furnaces_never_joins_inside_one_coil():
    # 同一卷内 P 的尾 run 与 R 的整个列表字面都是 7，但炉次不同
    p_tail = Piece("P", "卷2", "P", values=[5, 7], origin_start=0)
    r_piece = Piece("R", "卷2", "R", values=[7, 7], origin_start=0)
    delivery = deliver(Handover([p_tail, r_piece]))
    assert delivery.lengths("P") == [1, 1]
    assert delivery.lengths("R") == [2]


def test_cross_furnace_link_is_rejected():
    p = Piece("P", "卷1", "P", values=[7, 7])
    r = Piece("R", "卷1", "R", values=[7, 7])
    with pytest.raises(HandoverError, match="跨越炉次"):
        deliver(Handover([p, r], links=[Link("P", "R")]))


def test_link_requires_in_position_adjacency():
    # 左片覆盖原炉 [0,2)，右片自报起点 5（中间有空洞），凭据却声称直接接上
    p1 = Piece("P-1", "卷1", "P", values=[5, 5], origin_start=0)
    p2 = Piece("P-2", "卷2", "P", values=[5, 7], origin_start=5)
    with pytest.raises(HandoverError, match="不满足原位邻接"):
        deliver(Handover([p1, p2], links=[Link("P-1", "P-2", "P")]))


# ---------------------------------------------------------------------------
# 场景 2：撤掉相接凭据 + 声明中间缺段
# ---------------------------------------------------------------------------


def test_withdrawn_credential_and_declared_gap_keep_separate_results():
    p1 = Piece("P-a", "第一卷", "P", values=[5, 5], origin_start=0)
    p2 = Piece("P-b", "第二卷", "P", values=[5, 7], origin_start=2)
    gap = Gap("P", after_piece="P-a", before_piece="P-b", reason="unread_missing")

    delivery = deliver(Handover([p1, p2], gaps=[gap]))
    report = delivery.report("P")

    # 分别留 [2] 和 [1,1]，缺口在案
    assert report.chain_lengths == [[2], [1, 1]]
    assert report.segment_lengths == [2, 1, 1]
    assert len(report.gaps) == 1
    gap_record = report.gaps[0]
    assert gap_record.reason == "unread_missing"
    assert gap_record.after_piece == "P-a"
    assert gap_record.before_piece == "P-b"
    assert report.status == "fragmented"

    # 每条链的来源只涉及自己的片，没有任何段伪称横跨两片
    chain_a, chain_b = report.chains
    assert chain_a.piece_ids == ("P-a",)
    assert chain_b.piece_ids == ("P-b",)
    assert all(
        span.piece_id == "P-a" for seg in chain_a.segments for span in seg.sources
    )
    assert all(
        span.piece_id == "P-b" for seg in chain_b.segments for span in seg.sources
    )

    # 补回凭据（坐标本来邻接）后立即按同炉连续拼成 [3,1]
    rejoined = deliver(Handover([p1, p2], links=[Link("P-a", "P-b", "P")]))
    assert rejoined.lengths("P") == [3, 1]
    assert rejoined.report("P").gaps == ()


def test_gap_with_declared_origin_range_and_gap_only_furnace():
    p1 = Piece("P-a", "卷1", "P", values=[5, 5], origin_start=0)
    p2 = Piece("P-b", "卷3", "P", values=[7, 7], origin_start=6)
    gap = Gap(
        "P",
        after_piece="P-a",
        before_piece="P-b",
        origin_start=2,
        origin_stop=6,
        reason="missing_segment",
    )
    delivery = deliver(Handover([p1, p2], gaps=[gap]))
    report = delivery.report("P")
    assert report.chain_lengths == [[2], [2]]
    assert report.gaps[0].origin_start == 2
    assert report.gaps[0].origin_stop == 6

    # 只有缺段声明、片完全未读取到的炉次：保留缺口，绝不伪造空列表段
    missing_only = Gap("X", origin_start=0, origin_stop=4, reason="unread")
    delivery_x = deliver(Handover(pieces=[], gaps=[missing_only]))
    x_report = delivery_x.report("X")
    assert x_report.chains == ()
    assert x_report.explicit_empty is False
    assert len(x_report.gaps) == 1
    assert delivery_x.lengths("X") == []


# ---------------------------------------------------------------------------
# 场景 3：NaN 不跨界并；-0.0 / +0.0 照原比较相等
# ---------------------------------------------------------------------------


def test_nan_boundaries_verified_with_numpy_backend_run_lengths():
    nan = float("nan")
    p1 = Piece("N-1", "卷A", "P", values=[5, 5, nan], origin_start=0)
    p2 = Piece("N-2", "卷B", "P", values=[nan, 7], origin_start=3)

    # 题面指定的原读法核对：NumPy 后端 ak.run_lengths 对实际拼接结果为 [2,1,1,1]
    concatenated = ak.concatenate([ak.Array([5, 5, nan]), ak.Array([nan, 7])])
    assert ak.run_lengths(concatenated).to_list() == [2, 1, 1, 1]
    # 本题环境的 NumPy 后端：叶子布局是 NumpyArray，缓冲为 np.ndarray
    assert isinstance(concatenated.layout, ak.contents.NumpyArray)
    assert isinstance(concatenated.layout.data, np.ndarray)

    delivery = deliver(Handover([p1, p2], links=[Link("N-1", "N-2", "P")]))
    segments = delivery.report("P").chains[0].segments
    assert [segment.length for segment in segments] == [2, 1, 1, 1]

    # 两份 NaN 打印相同，但作为两个独立段存在，且分别来自两片，不能跨界并
    assert math.isnan(segments[1].value)
    assert math.isnan(segments[2].value)
    assert segments[1].sources[0].piece_id == "N-1"
    assert segments[2].sources[0].piece_id == "N-2"
    assert segments[1].length == 1 and segments[2].length == 1


def test_signed_zero_on_separate_pieces_merge_as_original_equality():
    p1 = Piece("Z-1", "卷A", "P", values=[1, -0.0], origin_start=0)
    p2 = Piece("Z-2", "卷B", "P", values=[0.0, 2], origin_start=2)  # 0.0 即 +0.0

    # 原比较：-0.0 == +0.0 为真，ak.run_lengths 口径把它们并成一段长度 2
    assert ak.run_lengths(ak.Array([1, -0.0, 0.0, 2])).to_list() == [1, 2, 1]
    assert ak.run_lengths(ak.Array([-0.0, 0.0])).to_list() == [2]

    delivery = deliver(Handover([p1, p2], links=[Link("Z-1", "Z-2", "P")]))
    segments = delivery.report("P").chains[0].segments
    assert [segment.length for segment in segments] == [1, 2, 1]

    zero_run = segments[1]
    assert zero_run.length == 2
    assert [span.piece_id for span in zero_run.sources] == ["Z-1", "Z-2"]
    assert zero_run.sources[0].local_lo == 1 and zero_run.sources[0].local_hi == 2
    assert zero_run.sources[1].local_lo == 0 and zero_run.sources[1].local_hi == 1


# ---------------------------------------------------------------------------
# 场景 4：底层缓冲带实际前缀的列表切片
# ---------------------------------------------------------------------------


def test_numpy_buffer_view_with_real_prefix_excludes_prefix():
    base = np.array([99.0, 5.0, 5.0, 7.0])  # 前缀 99 留在底层缓冲里
    view = base[1:]
    assert view.base is base
    assert view.ctypes.data - base.ctypes.data == base.dtype.itemsize

    piece = Piece("PFX-view", "卷X", "P", values=view, origin_start=0)
    delivery = deliver(Handover([piece]))

    assert delivery.lengths("P") == [2, 1]
    segments = delivery.report("P").chains[0].segments
    assert [
        (seg.length, seg.sources[0].local_lo, seg.sources[0].local_hi)
        for seg in segments
    ] == [(2, 0, 2), (1, 2, 3)]
    # 段长总和是切片长度 3，绝不是带前缀缓冲的长度 4
    assert sum(delivery.lengths("P")) == view.size == 3


def test_handover_local_interval_cuts_buffer_prefix():
    buffer = np.array([99, 98, 5, 5, 7], dtype=np.int64)
    piece = Piece(
        "PFX-interval",
        "卷X",
        "P",
        values=buffer,
        local_start=2,
        local_stop=5,
        origin_start=0,
    )
    delivery = deliver(Handover([piece]))
    assert delivery.lengths("P") == [2, 1]
    spans = [seg.sources[0] for seg in delivery.report("P").chains[0].segments]
    assert [
        (span.local_lo, span.local_hi, span.origin_lo, span.origin_hi) for span in spans
    ] == [
        (2, 4, 0, 2),
        (4, 5, 2, 3),
    ]


def test_awkward_slice_with_prefix_behind_it():
    big = ak.Array([99, 5, 5, 7])
    sliced = big[1:]
    piece = Piece("PFX-ak", "卷Y", "P", values=sliced, origin_start=0)
    delivery = deliver(Handover([piece]))
    assert delivery.lengths("P") == [2, 1]


# ---------------------------------------------------------------------------
# 旧入口：只处理一个数组照旧
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "array,expected",
    [
        ([5, 5, 5, 7], [3, 1]),
        ([], []),
        ([[5, 5], [], [5, 7], [7, 7]], [[2], [], [1, 1], [2]]),
        ([1.1, 1.1, 2.2, 3.3, 3.3], [2, 1, 2]),
    ],
)
def test_single_array_entry_matches_ak_run_lengths(array, expected):
    result = run_lengths_single_array(array)
    assert result.tolist() == expected
    assert (
        run_lengths_single_array(ak.Array(array)).tolist()
        == ak.run_lengths(ak.Array(array)).tolist()
    )


def test_deliver_pieces_convenience_entry():
    pieces = [
        Piece("P1", "卷1", "P", [5, 5]),
        Piece("P2", "卷2", "P", [5, 7], origin_start=2),
    ]
    delivery = deliver_pieces(pieces, links=[Link("P1", "P2", "P")])
    assert isinstance(delivery, Delivery)
    assert delivery.lengths("P") == [3, 1]


# ---------------------------------------------------------------------------
# 摘要复用：大卷只带核定段长/首尾值/范围
# ---------------------------------------------------------------------------


def _random_state(rng: random.Random) -> object:
    kind = rng.randrange(5)
    if kind == 0:
        return rng.randint(0, 4)
    if kind == 1:
        return float(rng.randint(0, 4))
    if kind == 2:
        return float("nan")
    if kind == 3:
        return rng.choice([-0.0, 0.0])
    return rng.randint(0, 2)


def _chain_length_map(delivery: Delivery) -> dict[str, list[list[int]]]:
    return {
        furnace: report.chain_lengths for furnace, report in delivery.reports.items()
    }


def test_summary_only_path_matches_raw_value_path():
    rng = random.Random(20261203)
    for trial in range(120):
        pieces: list[Piece] = []
        links: list[Link] = []
        for furnace_index in range(rng.randint(1, 3)):
            furnace = f"F{furnace_index}"
            seq = [_random_state(rng) for _ in range(rng.randint(1, 10))]
            cut_count = rng.randint(1, min(4, len(seq)))
            cuts = (
                sorted(rng.sample(range(1, len(seq)), cut_count - 1))
                if cut_count > 1
                else []
            )
            bounds = [0, *cuts, len(seq)]
            previous_id = None
            for part in range(cut_count):
                piece_id = f"{furnace}-t{trial}-p{part}"
                piece = Piece(
                    piece_id,
                    coil_id=rng.choice(["卷1", "卷2", "卷3"]),
                    furnace=furnace,
                    values=seq[bounds[part] : bounds[part + 1]],
                    origin_start=bounds[part],
                )
                pieces.append(piece)
                if previous_id is not None and rng.random() < 0.9:
                    links.append(Link(previous_id, piece_id, furnace))
                previous_id = piece_id

        raw_delivery = deliver(Handover(pieces=pieces, links=links))

        summary_pieces = []
        for piece in pieces:
            summary = summarize_piece(piece)
            summary_pieces.append(
                Piece(
                    piece_id=piece.piece_id,
                    coil_id=piece.coil_id,
                    furnace=piece.furnace,
                    values=None,
                    origin_start=piece.origin_start,
                    local_start=piece.local_start,
                    local_stop=piece.local_stop,
                    summary=summary,
                )
            )
        summary_delivery = deliver(Handover(pieces=summary_pieces, links=links))

        assert _chain_length_map(summary_delivery) == _chain_length_map(raw_delivery)
        # 摘要路径的段来源区间与原值路径完全一致
        for furnace, raw_report in raw_delivery.reports.items():
            sum_report = summary_delivery.report(furnace)
            raw_spans = [
                (seg.length, seg.sources)
                for chain in raw_report.chains
                for seg in chain.segments
            ]
            sum_spans = [
                (seg.length, seg.sources)
                for chain in sum_report.chains
                for seg in chain.segments
            ]
            assert raw_spans == sum_spans


# ---------------------------------------------------------------------------
# 对拍：短卷按炉实际拼接 vs 原 ak.run_lengths
# ---------------------------------------------------------------------------


def test_differential_short_rolls_per_chain_against_ak_run_lengths():
    rng = random.Random(59910)
    for trial in range(300):
        raw_by_piece: dict[str, list] = {}
        pieces: list[Piece] = []
        links: list[Link] = []
        canonical: dict[str, list] = {}

        for furnace_index in range(rng.randint(1, 4)):
            furnace = f"炉{furnace_index}"
            seq = [_random_state(rng) for _ in range(rng.randint(1, 14))]
            canonical[furnace] = seq

            part_count = rng.randint(1, min(4, len(seq)))
            cuts = (
                sorted(rng.sample(range(1, len(seq)), part_count - 1))
                if part_count > 1
                else []
            )
            bounds = [0, *cuts, len(seq)]

            previous_id = None
            for part in range(part_count):
                sub = seq[bounds[part] : bounds[part + 1]]
                piece_id = f"{furnace}/t{trial}/片{part}"
                raw_by_piece[piece_id] = list(sub)
                pieces.append(
                    Piece(
                        piece_id,
                        coil_id=rng.choice(["第一卷", "第二卷", "第三卷"]),
                        furnace=furnace,
                        values=list(sub),
                        origin_start=bounds[part],
                    )
                )
                # 随机保留/撤销相接凭据；撤销后该交界就是链间断点
                if previous_id is not None and rng.random() < 0.8:
                    links.append(Link(previous_id, piece_id, furnace))
                previous_id = piece_id

        delivery = deliver(Handover(pieces=pieces, links=links))

        # 每条相接链：按链内片序把原值实际拼接，再用原 ak.run_lengths 对拍
        for furnace, report in delivery.reports.items():
            for chain in report.chains:
                merged: list = []
                for piece_id in chain.piece_ids:
                    merged.extend(raw_by_piece[piece_id])
                oracle = ak.run_lengths(ak.Array(merged)).to_list()
                assert chain.lengths == oracle, (
                    f"trial={trial} furnace={furnace} chain={chain.piece_ids} "
                    f"got={chain.lengths} oracle={oracle}"
                )

                # 每段来源区间长度之和必须等于段长，且同链来源按原炉坐标连续铺完
                for segment in chain.segments:
                    assert (
                        sum(span.local_hi - span.local_lo for span in segment.sources)
                        == segment.length
                    )
                    origins = [
                        (span.origin_lo, span.origin_hi)
                        for span in segment.sources
                        if span.origin_lo is not None
                    ]
                    assert sum(hi - lo for lo, hi in origins) == segment.length

        # 所有相邻拆分都持有凭据时，每炉展平结果必须等于整炉 canonical 序列的
        # 原 ak.run_lengths（真正的“按炉实际拼接后对拍”）
        all_linked_pieces: list[Piece] = []
        all_linked_links: list[Link] = []
        for furnace, seq in canonical.items():
            part_count = rng.randint(1, min(3, len(seq)))
            cuts = (
                sorted(rng.sample(range(1, len(seq)), part_count - 1))
                if part_count > 1
                else []
            )
            bounds = [0, *cuts, len(seq)]
            previous_id = None
            for part in range(part_count):
                piece_id = f"ALL/{furnace}/t{trial}/p{part}"
                all_linked_pieces.append(
                    Piece(
                        piece_id,
                        coil_id=f"卷{rng.randint(1, 3)}",
                        furnace=furnace,
                        values=list(seq[bounds[part] : bounds[part + 1]]),
                        origin_start=bounds[part],
                    )
                )
                if previous_id is not None:
                    all_linked_links.append(Link(previous_id, piece_id, furnace))
                previous_id = piece_id

        all_delivery = deliver(
            Handover(pieces=all_linked_pieces, links=all_linked_links)
        )
        for furnace, seq in canonical.items():
            expected = ak.run_lengths(ak.Array(list(seq))).to_list()
            assert all_delivery.lengths(furnace) == expected, (
                f"all-linked trial={trial} furnace={furnace} "
                f"got={all_delivery.lengths(furnace)} expected={expected}"
            )


def test_empty_summary_contract():
    summary = RunSummary(lengths=(), count=0)
    assert summary.first_run_length == 0
    piece = Piece("empty", "卷1", "E", values=[])
    assert summarize_piece(piece) == summary or summarize_piece(piece).lengths == ()
    assert deliver([piece]).lengths("E") == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
