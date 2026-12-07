#!/usr/bin/env python3
"""Generate the synthetic "long day sheet" fixture.

The sheet contains many consecutive registration segments whose printed
URI wording repeats verbatim (paired segments per day path family).  Every
row still gets its own original registration number and its own verified
file number, so a correct parser must keep all actual members instead of
collapsing identical printed strings.

One deliberate anomaly mirrors the A/B/C lesson: the very first row prints
the single-slash form and confirms a different physical file, which is a
conflict under the WHATWG merged key.
"""

from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUTPUT = HERE / "long_day_sheet.jsonl"

FAMILIES = 60
SEGMENTS_PER_FAMILY = 2
ROWS_PER_SEGMENT = 60


def main() -> None:
    seq = 0
    lines: list[str] = []
    for family in range(FAMILIES):
        path_name = f"day-{family:03d}"
        family_file = f"DOC-DAY-{family:03d}"
        for twin in range(SEGMENTS_PER_FAMILY):
            segment_index = family * SEGMENTS_PER_FAMILY + twin
            segment_id = f"S-{segment_index:03d}"
            for row_index in range(ROWS_PER_SEGMENT):
                seq += 1
                reg_id = f"R-{seq:06d}"
                if row_index % 2 == 0:
                    uri_text = f"file:/daily/{path_name}"
                else:
                    uri_text = f"file:///daily/{path_name}"
                file_no = family_file
                note = ""
                if seq == 1:
                    file_no = "DOC-LONG-ANOMALY"
                    note = "刻意注入：同字样键下证实为不同实物文件"
                record = {
                    "reg_id": reg_id,
                    "uri_text": uri_text,
                    "file_no": file_no,
                    "segment_id": segment_id,
                    "line_no": row_index + 1,
                }
                if note:
                    record["note"] = note
                lines.append(json.dumps(record, ensure_ascii=False))
    OUTPUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(
        f"wrote {len(lines)} rows, {FAMILIES * SEGMENTS_PER_FAMILY} segments -> {OUTPUT}"
    )


if __name__ == "__main__":
    main()
