"""分卷交接 -> 每炉 ``ak.run_lengths`` 口径连续段的核心实现。

设计要点
--------
1. 段长口径完全委托 ``ak.run_lengths``：每片先用原读法核定自己的 run 摘要
   （段长、各段值、首尾值、范围）。旧的“只处理一个数组”入口
   :func:`run_lengths_single_array` 就是 ``ak.run_lengths`` 的薄封装，保持照旧。
2. 跨卷/跨片**不整批堆数组**，也不为接同一炉的跨卷段而展开每份原值：
   拼接只在摘要上做“片界首尾 run 是否同值”的算术合并。
3. 片界同值判定沿用 ``ak.run_lengths`` 的相邻比较口径
   （其实现为 ``data[1:] != data[:-1]``，NumPy 后端即逐元素比较）：
   ``NaN != NaN`` 所以两份打印相同的 NaN 不能跨界并；``-0.0 == +0.0``
   所以分居两片的正负零照常合并。
4. 只有交接单 :class:`~smelting_handover.model.Link` 凭据 + 同炉 + 原位邻接
   才会形成链并合并；同字面状态的异炉片段（P 尾的 7 与 R 的 7）、
   明确空列表（Q=[]）、无凭据/声明缺段都各自保留独立结果或缺口。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import awkward as ak

from .model import (
    ChainResult,
    Delivery,
    FurnaceReport,
    Gap,
    GapRecord,
    Handover,
    HandoverError,
    Link,
    Piece,
    RunSummary,
    Segment,
    SourceSpan,
)

__all__ = [
    "run_lengths_single_array",
    "summarize_piece",
    "boundary_runs_joinable",
    "deliver",
    "deliver_pieces",
]


def run_lengths_single_array(array: Any, **kwargs: Any) -> Any:
    """原来只处理一个数组的入口，照旧直接使用 ``ak.run_lengths``。

    典型用法是把整份冶炼日报的每炉状态写成一个长短列表数组
    （如 ``ak.Array([[5, 5], [], [5, 7], [7, 7]])``），一次调用得到
    每炉段长 ``[[2], [], [1, 1], [2]]``。run 不会跨越子列表边界；
    分卷交接的跨片相接由 :func:`deliver` 在其之上完成。
    """
    return ak.run_lengths(array, **kwargs)


def summarize_piece(piece: Piece) -> RunSummary:
    """用 ``ak.run_lengths`` 核定一片有效局部区间的 run 摘要。

    若片自带经原读法核定的 :class:`RunSummary`，直接复用（大卷路径，不碰原值）。
    否则只对交接单选中的逻辑切片 ``piece.values[local_start:local_stop]``
    计算——底层缓冲里的实际前缀（如 ``base[1:]`` 的 ``base[0]``）不在逻辑区间内，
    不会进入炉次。
    """
    if piece.summary is not None:
        summary = piece.summary
        if summary.count != sum(summary.lengths):
            raise HandoverError(
                f"片 {piece.piece_id} 的摘要范围 {summary.count} 与段长之和 "
                f"{sum(summary.lengths)} 不一致"
            )
        return summary

    effective = piece.effective_slice()
    if effective is None:
        raise HandoverError(
            f"片 {piece.piece_id} 既没有 values 也没有 summary，无法核定段长"
        )

    lengths = tuple(int(length) for length in ak.run_lengths(effective).to_list())
    values = ak.to_list(effective)
    if not isinstance(values, list):  # 理论上一维/嵌套输入都应返回 list；兜底标量
        values = [values]

    if not values:
        return RunSummary(
            lengths=(), first_value=None, last_value=None, count=0, run_values=()
        )

    offsets: list[int] = []
    offset = 0
    for length in lengths:
        offsets.append(offset)
        offset += length
    run_values = tuple(values[position] for position in offsets)

    return RunSummary(
        lengths=lengths,
        first_value=values[0],
        last_value=values[-1],
        count=len(values),
        run_values=run_values,
    )


def boundary_runs_joinable(left_last_value: Any, right_first_value: Any) -> bool:
    """两片交界处的首尾 run 是否应合并（与 ``ak.run_lengths`` 同比较口径）。

    仅判断“左片最后一个状态”与“右片第一个状态”是否相等；调用方还须保证
    同炉且有确认相接凭据、坐标原位邻接。
    """
    if left_last_value is None or right_first_value is None:
        return False
    # Python/NumPy 标量的 == 与 ak.run_lengths 的 data[1:] != data[:-1] 同口径：
    # float('nan') == float('nan') 为 False；-0.0 == +0.0 为 True。
    return bool(left_last_value == right_first_value)


def _source_span(piece: Piece, effective_lo: int, effective_hi: int) -> SourceSpan:
    local_lo = piece.local_start + effective_lo
    local_hi = piece.local_start + effective_hi
    if piece.origin_start is None:
        origin_lo = origin_hi = None
    else:
        origin_lo = piece.origin_start + effective_lo
        origin_hi = piece.origin_start + effective_hi
    return SourceSpan(
        piece_id=piece.piece_id,
        coil_id=piece.coil_id,
        local_lo=local_lo,
        local_hi=local_hi,
        origin_lo=origin_lo,
        origin_hi=origin_hi,
    )


def _run_offsets(lengths: Sequence[int]) -> list[int]:
    offsets: list[int] = []
    offset = 0
    for length in lengths:
        offsets.append(offset)
        offset += length
    return offsets


def _segment_value(summary: RunSummary, run_index: int) -> Any:
    run_values = summary.run_values
    if run_values is not None and run_index < len(run_values):
        return run_values[run_index]
    return summary.first_value


def _build_chain(
    chain: Sequence[Piece], summaries: dict[str, RunSummary]
) -> ChainResult:
    """把一条已确认相接的片链在摘要上拼成段序列（不展开/拼接原值）。"""
    chain_id = chain[0].piece_id
    furnace = chain[0].furnace
    segments: list[Segment] = []

    for index, piece in enumerate(chain):
        summary = summaries[piece.piece_id]
        lengths = summary.lengths
        offsets = _run_offsets(lengths)

        if index == 0 or not lengths:
            # 链首片（或空片）：各 run 原样成段。空片 lengths 为空，不产生段。
            for run_index, length in enumerate(lengths):
                segments.append(
                    Segment(
                        length=length,
                        value=_segment_value(summary, run_index),
                        sources=(
                            _source_span(
                                piece, offsets[run_index], offsets[run_index] + length
                            ),
                        ),
                    )
                )
            continue

        previous = chain[index - 1]
        previous_summary = summaries[previous.piece_id]
        junction_ok = boundary_runs_joinable(
            previous_summary.last_value, summary.first_value
        )

        if junction_ok and previous_summary.lengths and lengths:
            # 片界首尾 run 同值：把右片首 run 并入链尾段，来源区间累加。
            first_length = lengths[0]
            first_span = _source_span(piece, offsets[0], offsets[0] + first_length)
            tail = segments[-1]
            merged_value = tail.value if tail.value is not None else summary.first_value
            segments[-1] = Segment(
                length=tail.length + first_length,
                value=merged_value,
                sources=tail.sources + (first_span,),
            )
            start_run = 1
        else:
            start_run = 0

        for run_index in range(start_run, len(lengths)):
            length = lengths[run_index]
            segments.append(
                Segment(
                    length=length,
                    value=_segment_value(summary, run_index),
                    sources=(
                        _source_span(
                            piece, offsets[run_index], offsets[run_index] + length
                        ),
                    ),
                )
            )

    return ChainResult(
        chain_id=chain_id,
        furnace=furnace,
        piece_ids=tuple(piece.piece_id for piece in chain),
        segments=tuple(segments),
    )


def _validate_links(
    handover: Handover,
    pieces_by_id: dict[str, Piece],
    summaries: dict[str, RunSummary],
) -> None:
    for link in handover.links:
        if link.left_piece not in pieces_by_id:
            raise HandoverError(f"相接凭据引用了不存在的片: {link.left_piece!r}")
        if link.right_piece not in pieces_by_id:
            raise HandoverError(f"相接凭据引用了不存在的片: {link.right_piece!r}")

        left = pieces_by_id[link.left_piece]
        right = pieces_by_id[link.right_piece]

        if left.furnace != right.furnace:
            raise HandoverError(
                f"相接凭据 {left.piece_id} -> {right.piece_id} 跨越炉次 "
                f"({left.furnace!r} 与 {right.furnace!r})；同字面状态也不得跨炉相接"
            )
        if link.furnace is not None and link.furnace != left.furnace:
            raise HandoverError(
                f"相接凭据声明炉次 {link.furnace!r} 与片实际炉次 {left.furnace!r} 不一致"
            )

        left_summary = summaries[left.piece_id]
        if left.origin_start is not None and right.origin_start is not None:
            expected_origin = left.origin_start + left_summary.count
            if right.origin_start != expected_origin:
                raise HandoverError(
                    f"相接凭据 {left.piece_id} -> {right.piece_id} 不满足原位邻接: "
                    f"左片原炉起点 {left.origin_start} + 有效长度 {left_summary.count} "
                    f"应为 {expected_origin}，右片原炉起点为 {right.origin_start}"
                )


def _chain_components(
    handover: Handover,
    pieces_by_id: dict[str, Piece],
    order: dict[str, int],
) -> dict[str, list[list[Piece]]]:
    successor: dict[str, str] = {}
    predecessor: dict[str, str] = {}

    for link in handover.links:
        left_id = link.left_piece
        right_id = link.right_piece
        if left_id in successor:
            raise HandoverError(f"片 {left_id!r} 有多个后继相接凭据（链分叉）")
        if right_id in predecessor:
            raise HandoverError(f"片 {right_id!r} 有多个前驱相接凭据（链汇合）")
        successor[left_id] = right_id
        predecessor[right_id] = left_id

    pieces_by_furnace: dict[str, list[str]] = {}
    for piece_id, piece in pieces_by_id.items():
        pieces_by_furnace.setdefault(piece.furnace, []).append(piece_id)

    chains_by_furnace: dict[str, list[list[Piece]]] = {}
    for furnace, piece_ids in pieces_by_furnace.items():
        roots = [piece_id for piece_id in piece_ids if piece_id not in predecessor]
        roots.sort(key=lambda piece_id: order[piece_id])

        chains: list[list[Piece]] = []
        for root in roots:
            chain: list[Piece] = []
            current: str | None = root
            seen: set[str] = set()
            while current is not None:
                if current in seen:
                    raise HandoverError("相接凭据形成环，无法排序片链")
                seen.add(current)
                chain.append(pieces_by_id[current])
                current = successor.get(current)
            chains.append(chain)
        chains_by_furnace[furnace] = chains

    return chains_by_furnace


def _as_handover(handover: Handover | Sequence[Piece]) -> Handover:
    if isinstance(handover, Handover):
        return handover
    return Handover(pieces=handover)


def deliver(handover: Handover | Sequence[Piece]) -> Delivery:
    """按交接单把各卷片交付为每炉的连续段结果。

    参数可以是 :class:`Handover`，也可以直接传片序列（无凭据时每片独立成链）。
    返回 :class:`Delivery`；关键口径见模块文档。
    """
    ho = _as_handover(handover)

    pieces_by_id: dict[str, Piece] = {}
    order: dict[str, int] = {}
    for index, piece in enumerate(ho.pieces):
        if not isinstance(piece, Piece):
            raise HandoverError("Handover.pieces 中的元素必须是 Piece 实例")
        if piece.piece_id in pieces_by_id:
            raise HandoverError(f"片 id 重复: {piece.piece_id!r}")
        pieces_by_id[piece.piece_id] = piece
        order[piece.piece_id] = index

    summaries = {
        piece_id: summarize_piece(piece) for piece_id, piece in pieces_by_id.items()
    }
    _validate_links(ho, pieces_by_id, summaries)
    chains_by_furnace = _chain_components(ho, pieces_by_id, order)

    reports: dict[str, FurnaceReport] = {}
    for furnace, chains in chains_by_furnace.items():
        chain_results = tuple(_build_chain(chain, summaries) for chain in chains)
        gap_records = tuple(
            GapRecord(
                furnace=gap.furnace,
                after_piece=gap.after_piece,
                before_piece=gap.before_piece,
                origin_start=gap.origin_start,
                origin_stop=gap.origin_stop,
                reason=gap.reason,
            )
            for gap in ho.gaps
            if gap.furnace == furnace
        )
        explicit_empty = any(
            summaries[piece.piece_id].count == 0
            for piece in pieces_by_id.values()
            if piece.furnace == furnace
        )
        reports[furnace] = FurnaceReport(
            furnace=furnace,
            chains=chain_results,
            gaps=gap_records,
            explicit_empty=explicit_empty,
        )

    # 只在缺段声明中出现、连片都未读取到的炉次：保留缺口报告，不伪造空列表。
    for gap in ho.gaps:
        if gap.furnace not in reports:
            reports[gap.furnace] = FurnaceReport(
                furnace=gap.furnace,
                chains=(),
                gaps=(
                    GapRecord(
                        furnace=gap.furnace,
                        after_piece=gap.after_piece,
                        before_piece=gap.before_piece,
                        origin_start=gap.origin_start,
                        origin_stop=gap.origin_stop,
                        reason=gap.reason,
                    ),
                ),
                explicit_empty=False,
            )

    return Delivery(reports)


def deliver_pieces(
    pieces: Sequence[Piece],
    links: Sequence[Link] = (),
    gaps: Sequence[Gap] = (),
) -> Delivery:
    """:func:`deliver` 的关键字便捷入口。"""
    return deliver(Handover(pieces=pieces, links=links, gaps=gaps))
