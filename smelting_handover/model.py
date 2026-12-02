"""交接单与冶炼分段的领域数据模型。

术语对照（题目口径）：

- 炉（furnace）：一炉冶炼，对应一条按时间排列的状态序列（Awkward 长短列表）。
- 卷（coil）：日报的一个分卷/批次容器，如“第一卷”“第二卷”。
- 片（piece/slice）：卷内的一个状态片段；交接单为每片注明
  真实炉次 ``furnace``、片内局部区间 ``local_start/local_stop``、
  以及该区间首值在原炉序列中的起点 ``origin_start``。
- 相接凭据（:class:`Link`）：交接单明确声明的“相邻两片确实接上”。
  只有 ``同一炉`` 且 ``原炉坐标原位邻接`` 的两片才允许在片界合并 run。
- 缺段（:class:`Gap`）：未读取到/被声明缺失的中间段，以一等结果保留，
  绝不把两侧片段伪称成连续的一炉。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = [
    "HandoverError",
    "RunSummary",
    "Piece",
    "Link",
    "Gap",
    "SourceSpan",
    "Segment",
    "ChainResult",
    "GapRecord",
    "FurnaceReport",
    "Delivery",
    "Handover",
]


class HandoverError(ValueError):
    """交接单自相矛盾或不满足跨片相接条件。"""


@dataclass(frozen=True)
class RunSummary:
    """一片状态序列经原读法（``ak.run_lengths`` 口径）核定的 run 摘要。

    大卷场景下每片可以只携带本摘要参与跨卷拼接，无需再展开原值：

    - ``lengths``：该片自身的段长序列，即 ``ak.run_lengths(effective)`` 的结果；
    - ``run_values``：与 ``lengths`` 对齐的各段状态值（摘要路径可缺省）；
    - ``first_value`` / ``last_value``：该片有效区间的首/尾状态值（首尾值）；
    - ``count``：有效区间内的状态总数（范围），应等于 ``sum(lengths)``。
    """

    lengths: tuple[int, ...]
    first_value: Any = None
    last_value: Any = None
    count: int = 0
    run_values: tuple[Any, ...] | None = None

    @property
    def first_run_length(self) -> int:
        return self.lengths[0] if self.lengths else 0

    @property
    def last_run_length(self) -> int:
        return self.lengths[-1] if self.lengths else 0


@dataclass(frozen=True)
class Piece:
    """交接单中的一个片（片段）。

    ``values`` 是片的状态序列（list / NumPy 数组 / ``ak.Array`` 均可）。
    它可以是底层缓冲带实际前缀的列表切片（例如 ``base[1:]``）：计算只使用
    ``values[local_start:local_stop]`` 这个逻辑区间，前缀不会进入炉次。

    若该片在原读法阶段已经核定过段长与首尾值，可直接给 ``summary`` 并令
    ``values=None``，拼接与重查全程复用摘要。
    """

    piece_id: str
    coil_id: str
    furnace: str
    values: Any = None
    origin_start: int | None = None
    local_start: int = 0
    local_stop: int | None = None
    summary: RunSummary | None = None
    note: str | None = None

    def effective_slice(self) -> Any:
        """返回交接单局部区间选中的逻辑序列；无 ``values`` 时返回 ``None``。"""
        if self.values is None:
            return None
        stop = len(self.values) if self.local_stop is None else self.local_stop
        return self.values[self.local_start : stop]

    def effective_count(self) -> int:
        if self.summary is not None:
            return self.summary.count
        return len(self.effective_slice())


@dataclass(frozen=True)
class Link:
    """相接凭据：声明 ``left_piece`` 与 ``right_piece`` 是同一炉内原位邻接的两片。"""

    left_piece: str
    right_piece: str
    furnace: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class Gap:
    """缺段声明：两片之间存在未读取到（或明确缺失）的一段。

    坐标均可缺省；给出 ``origin_start/origin_stop`` 时表示缺段在原炉序列中的范围。
    """

    furnace: str
    after_piece: str | None = None
    before_piece: str | None = None
    origin_start: int | None = None
    origin_stop: int | None = None
    reason: str = "missing_segment"
    note: str | None = None


@dataclass(frozen=True)
class SourceSpan:
    """一个输出段在某个原片内的来源区间（原片区间）。

    - ``local_lo/local_hi``：片 ``values`` 坐标下的局部区间（含首、不含尾）；
    - ``origin_lo/origin_hi``：同一区间在原炉 canonical 序列中的坐标，未知为 ``None``。
    """

    piece_id: str
    coil_id: str
    local_lo: int
    local_hi: int
    origin_lo: int | None
    origin_hi: int | None


@dataclass(frozen=True)
class Segment:
    """一个连续段：段长（``ak.run_lengths`` 口径）、段值与覆盖的原片区间。"""

    length: int
    value: Any
    sources: tuple[SourceSpan, ...]


@dataclass(frozen=True)
class ChainResult:
    """一条已确认相接的片链拼接后得到的段序列。

    链内跨片边界已经按原比较口径合并首尾 run；链与链之间（缺段/无凭据）不合并。
    """

    chain_id: str
    furnace: str
    piece_ids: tuple[str, ...]
    segments: tuple[Segment, ...]

    @property
    def lengths(self) -> list[int]:
        return [segment.length for segment in self.segments]


@dataclass(frozen=True)
class GapRecord:
    """结果中的缺段记录（与 :class:`Gap` 对应，保留定位信息）。"""

    furnace: str
    after_piece: str | None
    before_piece: str | None
    origin_start: int | None
    origin_stop: int | None
    reason: str


@dataclass(frozen=True)
class FurnaceReport:
    """单炉的完整交接结果：若干相接链 + 缺段 + 空列表标记。"""

    furnace: str
    chains: tuple[ChainResult, ...]
    gaps: tuple[GapRecord, ...]
    explicit_empty: bool = False

    @property
    def segment_lengths(self) -> list[int]:
        """按链顺序展平的全部段长（缺段不是段，不会产生长度）。"""
        return [length for chain in self.chains for length in chain.lengths]

    @property
    def chain_lengths(self) -> list[list[int]]:
        """每条相接链各自的段长，例如撤凭据后 P 为 ``[[2], [1, 1]]``。"""
        return [chain.lengths for chain in self.chains]

    @property
    def status(self) -> str:
        """``explicit_empty`` / ``fragmented`` / ``continuous`` 三种各自的情况。"""
        if self.explicit_empty and all(not chain.segments for chain in self.chains):
            return "explicit_empty"
        if self.gaps or any(
            not chain.segments or len(self.chains) > 1 for chain in self.chains
        ):
            return "fragmented"
        return "continuous"


@dataclass(frozen=True)
class Delivery:
    """整份交接单的入库结果：炉次 id -> :class:`FurnaceReport`。"""

    reports: Mapping[str, FurnaceReport]

    def report(self, furnace: str) -> FurnaceReport:
        try:
            return self.reports[furnace]
        except KeyError:
            raise HandoverError(f"交接单中没有炉次 {furnace!r}") from None

    def lengths(self, furnace: str) -> list[int]:
        """该炉展平后的段长（单链完整相接时即最终入库段长，如 P -> ``[3, 1]``）。"""
        return self.report(furnace).segment_lengths

    def chain_lengths(self, furnace: str) -> list[list[int]]:
        return self.report(furnace).chain_lengths

    def length_map(self) -> dict[str, list[int]]:
        """``{炉次: 展平段长}`` 视图；含缺段的炉请改用 ``chain_lengths``。"""
        return {
            furnace: report.segment_lengths for furnace, report in self.reports.items()
        }


@dataclass(frozen=True)
class Handover:
    """交接单：片清单 + 相接凭据 + 缺段声明。"""

    pieces: Sequence[Piece]
    links: Sequence[Link] = ()
    gaps: Sequence[Gap] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "pieces", tuple(self.pieces))
        object.__setattr__(self, "links", tuple(self.links))
        object.__setattr__(self, "gaps", tuple(self.gaps))
