# smelting_handover

冶炼日报分卷交接的领域库：把每炉写成 Awkward 长短列表的顺序状态，按
`ak.run_lengths` 的口径交付连续段；支持一炉拆到多个卷/片、交接单凭据确认
跨片相接、缺段与明确空列表分别处理、以及只复用每片已核定的段长/首尾值摘要
（不为跨卷拼接展开原值）。

## 核心规则

- 段长口径 = `ak.run_lengths`：片内 run 由原读法核定（`summarize_piece`）。
- 跨片只在摘要上合并片界首尾 run，条件是交接单 `Link` 凭据 + 同炉 +
  原炉坐标原位邻接（`right.origin_start == left.origin_start + left.count`）。
- 同字面状态不等于可接：异炉片段（如 P 尾的 `7` 与 R 的 `[7,7]`）永不跨炉合并。
- 片界同值沿用 `ak.run_lengths` 的相邻比较：`NaN != NaN`（两份打印相同的
  NaN 不跨界并），`-0.0 == +0.0`（分居两片的正负零照常合并）。
- 明确空列表（如已结束空炉 `Q=[]`）产出 `[]`；无凭据/声明的缺段产出独立链
  与 `GapRecord`，不伪称整炉连续。
- 片可以是底层缓冲带实际前缀的列表切片（`base[1:]`）或用 `local_start/local_stop`
  圈定局部区间；前缀值不进入炉次。
- 旧的单数组入口 `run_lengths_single_array` 直接委托 `ak.run_lengths`，行为不变。

## 用法

```python
from smelting_handover import Piece, Link, Gap, Handover, deliver

delivery = deliver(Handover(
    pieces=[
        Piece("P-1", "卷1", "P", [5, 5], origin_start=0),
        Piece("Q-1", "卷1", "Q", [], origin_start=0),
        Piece("P-2", "卷2", "P", [5, 7], origin_start=2),
        Piece("R-2", "卷2", "R", [7, 7], origin_start=0),
    ],
    links=[Link("P-1", "P-2", furnace="P")],
))

delivery.lengths("P")          # [3, 1]
delivery.lengths("Q")          # []
delivery.lengths("R")          # [2]
delivery.report("P").chains[0].segments[0].sources
# (SourceSpan(piece_id='P-1', coil_id='卷1', local_lo=0, local_hi=2, origin_lo=0, origin_hi=2),
#  SourceSpan(piece_id='P-2', coil_id='卷2', local_lo=0, local_hi=1, origin_lo=2, origin_hi=3))
```

缺段场景不传 `Link`，改传 `Gap`：

```python
report = deliver(Handover([p1, p2], gaps=[Gap("P", after_piece="P-1", before_piece="P-2")])).report("P")
report.chain_lengths   # [[2], [1, 1]]
report.gaps            # (GapRecord(...),)
```

大卷摘要路径：先用原读法得到 `RunSummary(lengths=..., first_value=..., last_value=..., count=...)`，
再以 `Piece(..., values=None, summary=summary)` 参与交付；拼接全程只读摘要。

## 验证

- `test_smelting_handover.py`（仓库根目录）覆盖题面全部数字场景、前缀缓冲、
  摘要复用，以及 300+ 组短卷随机用例与“按炉实际拼接后对拍 `ak.run_lengths`”。
- `demo_smelting_handover.py` 可直接运行，打印三个题面场景的结果。
