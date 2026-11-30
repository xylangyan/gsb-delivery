"""Walkthrough of the sign-off sheet scenarios from the task description.

Run from the repository root with:

    .venv/bin/python examples/walkthrough.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from acquisition.model import Approval, Submission, WriteBackRecord
from acquisition.volume import AcquisitionVolume

ORIGINAL = bytes.fromhex("AA CC F0")


def banner(title):
    print(f"\n=== {title} ===")


def show(volume, committed=None):
    buf = committed if committed is not None else volume.working_bytes()
    print(f"working roll : {buf.hex(' ').upper()}")
    print(f"original roll: {volume.original.hex(' ').upper()}")


def main():
    banner("original roll and the two Kaitai views")
    volume = AcquisitionVolume(ORIGINAL)
    volume.declare_substream("s1", length=2, parent_offset=0)
    volume.declare_substream("s2", length=2, parent_offset=1)
    roll = volume.reparse(ORIGINAL)
    print("header view u1     :", [f"{c.value:02X}" for c in roll.cells])
    pair = roll.nibbles_at(1)
    print("calibration view   :", f"high={pair.high:X} low={pair.low:X}")

    sheet1 = Submission(
        substream_id="s1",
        payload=bytes.fromhex("AA AC"),
        parent_offset=0,
        approvals=[Approval.high_nibble(1, 0xA, source="sheet-1")],
    )
    sheet2 = Submission(
        substream_id="s2",
        payload=bytes.fromhex("C5 F0"),
        parent_offset=1,
        approvals=[Approval.low_nibble(0, 0x5, source="sheet-2")],
    )

    banner("arrival order sheet-1 then sheet-2")
    volume.ingest(sheet1)
    volume.ingest(sheet2)
    show(volume)
    committed = volume.commit()
    print("committed          :", committed.hex(" ").upper())

    banner("arrival order reversed")
    reversed_volume = AcquisitionVolume(ORIGINAL)
    reversed_volume.declare_substream("s1", length=2, parent_offset=0)
    reversed_volume.declare_substream("s2", length=2, parent_offset=1)
    reversed_volume.ingest(sheet2)
    reversed_volume.ingest(sheet1)
    print("committed          :", reversed_volume.commit().hex(" ").upper())

    banner("reopen committed roll in both views, with true parent positions")
    s1_view = volume.open_substream_view("s1", committed)
    s2_view = volume.open_substream_view("s2", committed)
    print(
        "s1 view bytes      :",
        s1_view.to_bytes().hex(" ").upper(),
        "parent_start =",
        s1_view.parent_start,
    )
    print(
        "s2 view bytes      :",
        s2_view.to_bytes().hex(" ").upper(),
        "parent_start =",
        s2_view.parent_start,
    )
    print("s1 signed high nibble:", f"{s1_view.nibbles_at(1).high:X}")
    print("s2 signed low nibble :", f"{s2_view.nibbles_at(0).low:X}")

    banner("third sheet signs high nibble with the original C")
    sheet3 = Submission(
        substream_id="s1",
        payload=bytes.fromhex("AA CC"),
        parent_offset=0,
        approvals=[Approval.high_nibble(1, 0xC, source="sheet-3")],
        source="sheet-3",
    )
    volume.ingest(sheet3)
    conflict = next(iter(volume.conflicts.values()))
    print(
        "conflicting original sign-offs:",
        [(e.source, f"{e.field_value:X}") for e in conflict.entries],
    )
    print("original roll still parses as CC at byte 1:", end=" ")
    print(f"{volume.reparse(volume.original).byte_at(1):02X}")
    volume.resolve_conflict(1, 4, 7, value=0xA, source="operator")
    print("after re-ticketing, committed:", volume.commit().hex(" ").upper())

    banner("same position + same value co-accepted, both sources kept")
    dup = Submission(
        substream_id="s1",
        payload=bytes.fromhex("AA AC"),
        parent_offset=0,
        approvals=[Approval.high_nibble(1, 0xA, source="sheet-1-copy")],
        source="sheet-1-copy",
    )
    clean = AcquisitionVolume(ORIGINAL)
    clean.declare_substream("s1", length=2, parent_offset=0)
    clean.declare_substream("s2", length=2, parent_offset=1)
    clean.ingest(sheet1)
    clean.ingest(dup)
    group = clean.effective_approvals()[0]
    print("sources on one field:", sorted(e.source for e in group))

    banner("nested substream sign-off lands on the true parent byte")
    nested = AcquisitionVolume(ORIGINAL)
    nested.declare_substream("outer", length=2, parent_offset=1)
    nested.declare_substream("inner", length=1, parent_offset=1, nested_in="outer")
    nested.ingest(
        Submission(
            substream_id="inner",
            payload=b"\x0f",
            parent_offset=1,
            approvals=[Approval.whole_byte(0, 0x0F, source="nested")],
        )
    )
    print("resolved parent byte:", nested.signed_fields("inner")[0]["parent_byte_pos"])
    print("committed            :", nested.commit().hex(" ").upper())

    banner("write-back record crossing the declared boundary")
    guarded = AcquisitionVolume(ORIGINAL)
    guarded.declare_substream("s1", length=2, parent_offset=0)
    guarded.declare_substream("s2", length=2, parent_offset=1)
    guarded.ingest(sheet1)
    guarded.ingest(sheet2)
    review = guarded.review_write_back_record(
        WriteBackRecord("wb-1", "s2", target_offset=1, data=b"\x00\x00")
    )
    print("touched parent positions:", review.touched)
    print("out-of-window positions :", review.out_of_window)
    print("preview (in-roll only)  :", review.preview)
    guarded.dismiss_review("wb-1")
    print("committed after review  :", guarded.commit().hex(" ").upper())


if __name__ == "__main__":
    main()
