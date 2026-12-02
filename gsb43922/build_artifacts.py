"""从 fixtures/*.xml 生成手中持有的两份结构化条目：

- flat_rows.json      入仓平表（含保存的原位置 src_pos / tag_seq / 祖先快照 / path）
- xmltodict_views.json 对每个文件用 xmltodict 默认 parse 得到的字典条目

运行：.venv/bin/python gsb43922/build_artifacts.py
"""

from __future__ import annotations

import json
from pathlib import Path

import packing_rebuild as pr


def main() -> None:
    rows: list[dict] = []
    views: dict[str, dict] = {}
    for filename in pr.fixture_xml_files():
        xml_text = pr.load_fixture_xml(filename)
        rows.extend(pr.flatten_ordered(xml_text, source_file=filename))
        views[filename] = pr.xmltodict_default_view(xml_text)

    flat_path = pr.FIXTURE_DIR / "flat_rows.json"
    views_path = pr.FIXTURE_DIR / "xmltodict_views.json"
    flat_path.write_text(
        json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    views_path.write_text(
        json.dumps(views, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"wrote {flat_path.relative_to(pr._WORKSPACE_ROOT)}: {len(rows)} rows")
    print(f"wrote {views_path.relative_to(pr._WORKSPACE_ROOT)}: {len(views)} files")


if __name__ == "__main__":
    main()
