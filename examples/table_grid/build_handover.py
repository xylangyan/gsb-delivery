#!/usr/bin/env python3
"""Regenerate the table-grid handover artifacts from handover.html.

Outputs next to this script:
  handover.md            default grid-faithful Markdown (pad switch off)
  handover_padded.md     same conversion with the width-padding switch on
  handover_grid.json     full grid data with original HTML positions
  handover_windows.json  scattered small windows queried in different orders

Run from the repository root:
    python examples/table_grid/build_handover.py
"""

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
sys.path.insert(0, str(REPO_ROOT))

import html2text  # noqa: E402
from html2text.table_grid import TablePage  # noqa: E402


def main() -> None:
    html = (HERE / "handover.html").read_text(encoding="utf-8")

    default = html2text.HTML2Text()
    (HERE / "handover.md").write_text(default.handle(html), encoding="utf-8")

    padded = html2text.HTML2Text()
    padded.pad_tables = True
    (HERE / "handover_padded.md").write_text(padded.handle(html), encoding="utf-8")

    page = TablePage.from_html(html)
    (HERE / "handover_grid.json").write_text(page.to_json(indent=2), encoding="utf-8")

    windows = [
        {
            "label": "group-department rows 1-2 cols 0-2",
            "table": 0,
            "window": page.window(0, 1, 0, 2, 2).to_dict(),
        },
        {
            "label": "group-assets tail colspan row only",
            "table": 1,
            "window": page.window(1, 6, 0, 6, 2).to_dict(),
        },
        {
            "label": "group-assets rowspan cut from below",
            "table": 1,
            "window": page.window(1, 3, 0, 4, 2).to_dict(),
        },
        {
            "label": "point query group-department origin",
            "table": 0,
            "point": page.point(0, 1, 0).to_dict(),
        },
    ]
    (HERE / "handover_windows.json").write_text(
        json.dumps(windows, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print("wrote handover.md, handover_padded.md, handover_grid.json,")
    print("handover_windows.json in", HERE)


if __name__ == "__main__":
    main()
