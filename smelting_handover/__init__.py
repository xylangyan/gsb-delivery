"""冶炼日报分卷交接：按炉交付 ``ak.run_lengths`` 口径的连续段。

快速示例（题面小件场景）::

    from smelting_handover import Piece, Link, Gap, Handover, deliver

    p1 = Piece("P-卷1", "第一卷", "P", [5, 5], origin_start=0)
    q  = Piece("Q-卷1", "第一卷", "Q", [], origin_start=0)          # 已结束的空炉
    p2 = Piece("P-卷2", "第二卷", "P", [5, 7], origin_start=2)      # 同一 P 的续片
    r  = Piece("R-卷2", "第二卷", "R", [7, 7], origin_start=0)     # 另炉 R

    delivery = deliver(Handover(
        pieces=[p1, q, p2, r],
        links=[Link("P-卷1", "P-卷2", furnace="P")],               # 交接单确认相接
    ))
    delivery.lengths("P")   # [3, 1]  （第一段 3 实际跨两卷）
    delivery.lengths("Q")   # []      （明确空列表）
    delivery.lengths("R")   # [2]

撤掉 P 的相接凭据并声明缺段时，``delivery.chain_lengths("P")`` 为
``[[2], [1, 1]]``，``delivery.report("P").gaps`` 保留缺口。

只处理一个数组的旧入口保持不变::

    from smelting_handover import run_lengths_single_array
    run_lengths_single_array(ak.Array([[5, 5], [], [5, 7], [7, 7]])).tolist()
    # [[2], [], [1, 1], [2]]
"""

from .core import (
    boundary_runs_joinable,
    deliver,
    deliver_pieces,
    run_lengths_single_array,
    summarize_piece,
)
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

__version__ = "0.1.0"

__all__ = [
    "__version__",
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
    "run_lengths_single_array",
    "summarize_piece",
    "boundary_runs_joinable",
    "deliver",
    "deliver_pieces",
]
