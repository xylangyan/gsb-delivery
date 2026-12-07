#!/usr/bin/env python3
"""按题面规格生成两个旧源库夹具（全部用本仓库 Uproot 写出，无需 ROOT C++/网络）。

- inputs/source1.root: 路径 station/h 的真实周期 ;1=11、;2=22、;3=33（依次写入三次）
- inputs/source2.root: 同路径 station/h 的真实周期 ;1=44

五个直方图采用完全相同的 TH1D 形状/标题/轴（仅 bin 正文与统计量不同），
因此碰撞坐标 station/h;1 两侧正文（11 与 44）的解压正文字节数相同，
可用于证明“正文大小相同也必须报路径与周期冲突”。
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import uproot

HERE = Path(__file__).resolve().parent
DEFAULT_INPUTS = HERE / "inputs"

HIST_TITLE = "station-h ordinary 1D histogram"
NBINS = 4


def signature_histogram(marker: int):
    """构造一个普通 TH1D：首个内部 bin 内容为 marker，其余为 0。"""
    data = np.zeros(NBINS + 2, dtype=np.float64)  # 含 underflow/overflow
    data[1] = float(marker)
    sumw2 = np.zeros_like(data)
    sumw2[1] = float(marker) * float(marker)
    return uproot.writing.identify.to_TH1x(
        fName="h",
        fTitle=HIST_TITLE,
        data=data,
        fEntries=float(marker),
        fTsumw=float(marker),
        fTsumw2=float(marker) * float(marker),
        fTsumwx=0.0,
        fTsumwx2=0.0,
        fSumw2=sumw2,
        fXaxis=uproot.writing.identify.to_TAxis(
            fName="xaxis",
            fTitle="",
            fNbins=NBINS,
            fXmin=0.0,
            fXmax=float(NBINS),
        ),
    )


def build_fixtures(inputs_dir: str | Path) -> dict[str, Path]:
    inputs_dir = Path(inputs_dir)
    inputs_dir.mkdir(parents=True, exist_ok=True)
    source1 = inputs_dir / "source1.root"
    source2 = inputs_dir / "source2.root"

    if source1.exists():
        source1.unlink()
    with uproot.recreate(str(source1)) as file:
        file["station/h"] = signature_histogram(11)  # -> station/h;1
        file["station/h"] = signature_histogram(22)  # -> station/h;2（未获批）
        file["station/h"] = signature_histogram(33)  # -> station/h;3（当时最高版）

    if source2.exists():
        source2.unlink()
    with uproot.recreate(str(source2)) as file:
        file["station/h"] = signature_histogram(44)  # -> station/h;1（真实第1版）

    inventory_lines = ["GSB60167 源库夹具盘点（由 make_fixtures.py 用 Uproot 生成）",
                       f"uproot {uproot.__version__} {uproot.__file__}", ""]
    for label, path in (("source1", source1), ("source2", source2)):
        inventory_lines.append(f"[{label}] {path} ({path.stat().st_size} bytes)")
        with uproot.open(str(path)) as directory:
            for query in directory.keys(recursive=True, cycle=True):
                key = directory.key(query)
                if key.fClassName.startswith("TH1"):
                    values = np.asarray(key.get().values(), dtype=float).tolist()
                    inventory_lines.append(
                        f"  {query:18s} class={key.fClassName} cycle={key.fCycle} "
                        f"fObjlen={key.fObjlen} payload={key.fNbytes - key.fKeylen} "
                        f"values={values}"
                    )
                else:
                    inventory_lines.append(f"  {query:18s} class={key.fClassName} cycle={key.fCycle}")
        inventory_lines.append("")

    (inputs_dir / "FIXTURE_INVENTORY.txt").write_text(
        "\n".join(inventory_lines), encoding="utf-8"
    )
    return {"source1": source1, "source2": source2}


def main() -> int:
    inputs_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_INPUTS
    paths = build_fixtures(inputs_dir)
    print("已生成源库夹具：")
    for label, path in paths.items():
        print(f"  {label}: {path} ({path.stat().st_size} bytes)")
    inventory = (inputs_dir / "FIXTURE_INVENTORY.txt").read_text(encoding="utf-8")
    print(inventory)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
