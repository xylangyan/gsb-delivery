from __future__ import annotations

import msgpack
import pytest
from msgpack.archive import (
    Archive,
    IncompleteBatchError,
    ItemConflictError,
    LateItemError,
    NothingToSealError,
    SealNotReadyError,
    SealOrderError,
)
from msgpack.archive.raw import parse_reports, ranges_equal


def pack_report(items, **kwargs):
    packer = msgpack.Packer(use_bin_type=False, **kwargs)
    return packer.pack([[time, original_id, body] for time, original_id, body in items])


def pack_items_raw(items: bytes, count: int) -> bytes:
    assert count <= 15
    return bytes([0x90 + count]) + items


def item_raw(time_bytes: bytes, id_bytes: bytes, body_bytes: bytes) -> bytes:
    return b"\x93" + time_bytes + id_bytes + body_bytes


@pytest.fixture()
def archive(tmp_path):
    archive = Archive(str(tmp_path / "archive"), stations=["B", "A"])
    yield archive
    archive.close()


def test_members_are_preserved_byte_for_byte(tmp_path):
    # 0xcd 00 02 is a non-shortest encoding of 2.  The map deliberately lists
    # "z" before "a"; re-packing would very likely reorder or shorten these.
    raw = pack_items_raw(
        item_raw(b"\xcd\x00\x02", b"\xa2A1", b"\x82\xa1z\x01\xa1a\x02")
        + item_raw(b"\x02", b"\xa2A2", b"\x01"),
        2,
    )
    archive = Archive(str(tmp_path / "a"), stations=["B", "A"])
    try:
        result = archive.ingest("A", raw, confirm_to=9)
        archive.confirm("B", 9)
        assert result.accepted_count == 2
        assert archive.read_original("A", "A1") == item_raw(
            b"\xcd\x00\x02", b"\xa2A1", b"\x82\xa1z\x01\xa1a\x02"
        )
        # The decoded value is the same as canonical encoding would produce.
        assert msgpack.unpackb(archive.read_original("A", "A1")) == [2, "A1", {"z": 1, "a": 2}]
        volume = archive.seal_until(9)
        assert volume.entries[1].time == 2
        assert archive.read_volume_member("A", "A1") == archive.read_original("A", "A1")
        assert archive.verify()
    finally:
        archive.close()


def test_sorted_by_time_then_station_order_then_id(tmp_path):
    archive = Archive(str(tmp_path / "a"), stations=["B", "A"])
    try:
        archive.ingest(
            "A", pack_report([(2, "A-late", 0), (2, "A-early", 0), (4, "A-4", 0)]), confirm_to=9
        )
        archive.ingest("B", pack_report([(2, 7, 0), (2, 3, 0), (3, 1, 0)]), confirm_to=9)
        volume = archive.seal_until(4)
        order = [(entry.station, entry.original_id) for entry in volume.entries]
        assert order == [
            ("B", 3),
            ("B", 7),
            ("A", "A-early"),
            ("A", "A-late"),
            ("B", 1),
            ("A", "A-4"),
        ]
        assert [entry.time for entry in volume.entries] == [2, 2, 2, 2, 3, 4]
    finally:
        archive.close()


def test_late_item_from_unconfirmed_station_joins_order(tmp_path):
    archive = Archive(str(tmp_path / "a"), stations=["B", "A"])
    try:
        archive.ingest("A", pack_report([(5, "A-5", 0), (8, "A-8", 0)]), confirm_to=9)
        archive.ingest("B", pack_report([(9, "B-9", 0)]), confirm_to=4)
        # B confirmed only to 4, so its older item may still arrive later.
        archive.ingest("B", pack_report([(5, "B-5", 0)]), confirm_to=9)
        volume = archive.seal_until(8)
        assert [(e.station, e.original_id) for e in volume.entries] == [
            ("B", "B-5"),
            ("A", "A-5"),
            ("A", "A-8"),
        ]
    finally:
        archive.close()


def test_confirmation_below_seal_time_blocks_volume(archive):
    archive.ingest("A", pack_report([(2, "A-2", 0), (6, "A-6", 0)]), confirm_to=6)
    archive.ingest("B", pack_report([]), confirm_to=1)
    with pytest.raises(SealNotReadyError) as excinfo:
        archive.seal_until(2)
    assert excinfo.value.missing == {"B": 1}
    assert archive.volumes() == ()
    assert archive.confirmation("A") == 6


def test_truncated_batch_does_not_advance_confirmation(archive):
    archive.ingest("B", pack_report([]), confirm_to=1)
    full = pack_report([(2, "B-2", 0), (5, "B-5", {"x": [1, 2, 3]})])
    cut = len(full) - 3  # cut inside the integer payload of the last item
    with pytest.raises(IncompleteBatchError):
        archive.ingest("B", full[:cut], confirm_to=5)
    assert archive.confirmation("B") == 1
    assert archive.entries("B") == ()
    result = archive.ingest("B", full, confirm_to=5)
    assert result.accepted_count == 2
    assert archive.confirmation("B") == 5


def test_chunk_boundaries_are_irrelevant(archive):
    archive.ingest("A", pack_report([]), confirm_to=9)
    batch = pack_report([(1, "x", {"nested": [1, {"k": b"v"}]}), (2, "y", None)])
    writer = archive.begin_batch("B", confirm_to=9)
    for index in range(0, len(batch), 3):
        writer.feed(batch[index : index + 3])
    result = writer.commit()
    assert result.accepted_count == 2
    volume = archive.seal_until(2)
    assert [entry.original_id for entry in volume.entries] == ["x", "y"]


def test_partial_batch_survives_process_restart(tmp_path):
    root = str(tmp_path / "a")
    archive = Archive(root, stations=["B", "A"])
    archive.ingest("A", pack_report([]), confirm_to=9)
    batch = pack_report([(3, "B-3", "payload")])
    writer = archive.begin_batch("B", confirm_to=9)
    writer.feed(batch[: len(batch) // 2])
    archive.close()

    archive = Archive(root, stations=["B", "A"])
    try:
        assert archive.has_active_batch
        writer = archive.resume_batch()
        writer.feed(batch[len(batch) // 2 :])
        result = writer.commit()
        assert result.accepted_count == 1
        assert archive.get("B", "B-3").time == 3
    finally:
        archive.close()


def test_identical_redelivery_is_deduplicated_after_reopen(tmp_path):
    root = str(tmp_path / "a")
    batch = pack_report([(2, "B-2", 0), (5, "B-5", {"k": "v"})])
    archive = Archive(root, stations=["B", "A"])
    archive.ingest("A", pack_report([(2, "A-2", 0), (6, "A-6", 0)]), confirm_to=6)
    archive.ingest("B", batch, confirm_to=5)
    volume = archive.seal_until(2)
    assert [(e.station, e.original_id) for e in volume.entries] == [
        ("B", "B-2"),
        ("A", "A-2"),
    ]
    archive.close()

    archive = Archive(root, stations=["B", "A"])
    try:
        result = archive.ingest("B", batch, confirm_to=5)
        assert result.accepted_count == 0
        assert result.duplicate_count == 2
        assert archive.verify()
        with pytest.raises(LateItemError):
            archive.ingest("B", pack_report([(1, "B-1", 0)]), confirm_to=2)
    finally:
        archive.close()


def test_same_id_different_bytes_is_a_conflict_and_keeps_volume(tmp_path):
    root = str(tmp_path / "a")
    archive = Archive(root, stations=["B", "A"])
    archive.ingest("A", pack_report([]), confirm_to=9)
    archive.ingest("B", pack_report([(2, "B-2", {"k": 1})]), confirm_to=9)
    volume = archive.seal_until(2)
    before = archive.read_volume_member("B", "B-2")

    # Same value as the original when decoded, but a different byte encoding.
    different = pack_items_raw(item_raw(b"\xcd\x00\x02", b"\xa3B-2", b"\x81\xa1k\x01"), 1)
    with pytest.raises(ItemConflictError) as excinfo:
        archive.ingest("B", different)
    assert excinfo.value.conflict.sealed is True
    assert archive.read_volume_member("B", "B-2") == before
    assert archive.verify()
    assert len(archive.volumes()) == 1
    assert archive.volumes()[0].sha256 == volume.sha256


def test_conflict_before_seal_is_reported_without_partial_batch(archive):
    archive.ingest("B", pack_report([(2, "B-2", 1)]), confirm_to=2)
    conflicting = pack_items_raw(item_raw(b"\x02", b"\xa3B-2", b"\x02"), 1)
    with pytest.raises(ItemConflictError):
        archive.ingest("B", conflicting + pack_report([(3, "B-3", 1)]))
    assert archive.get("B", "B-3") is None
    assert archive.confirmation("B") == 2


def test_ranges_report_original_and_volume_offsets(archive):
    archive.ingest("A", pack_report([]), confirm_to=9)
    batch = pack_report([(1, "pre", "abc"), (2, "target", {"long": "value"})])
    archive.ingest("B", batch, confirm_to=9)
    entry = archive.get("B", "target")
    original = archive.read_original(entry)
    assert batch[entry.original_range.start : entry.original_range.end] == original
    assert batch[entry.batch_range.start : entry.batch_range.end] == original
    assert batch[entry.stream_range.start : entry.stream_range.end] == original
    assert entry.original_range.length == len(original)

    volume = archive.seal_until(2)
    sealed = archive.get("B", "target")
    with open(volume.path, "rb") as fp:
        fp.seek(sealed.volume_range.start)
        assert fp.read(sealed.volume_range.length) == original
    assert sealed.volume_id == volume.volume_id
    assert archive.ranges("B", "target")["volume"] is not None


def test_second_volume_only_contains_later_members(archive):
    archive.ingest("A", pack_report([(2, "A-2", 0), (4, "A-4", 0), (6, "A-6", 0)]), confirm_to=9)
    archive.ingest("B", pack_report([(2, "B-2", 0), (5, "B-5", 0)]), confirm_to=9)
    first = archive.seal_until(2)
    second = archive.seal_until(5)
    assert [(e.station, e.original_id) for e in first.entries] == [
        ("B", "B-2"),
        ("A", "A-2"),
    ]
    assert [(e.station, e.original_id) for e in second.entries] == [
        ("A", "A-4"),
        ("B", "B-5"),
    ]
    with pytest.raises(NothingToSealError):
        archive.seal_until(5)
    with pytest.raises(SealOrderError):
        archive.seal_until(1)
    third = archive.seal_until(6)
    assert [(e.station, e.original_id) for e in third.entries] == [("A", "A-6")]


def test_parse_reports_rejects_trailing_garbage(tmp_path):
    batch = pack_report([(1, "x", 0)]) + b"\xc1"
    path = tmp_path / "bad.bin"
    path.write_bytes(batch)
    with pytest.raises(Exception):
        parse_reports(open(path, "rb"))


def test_ranges_equal_detects_single_byte_change(tmp_path):
    left = tmp_path / "left"
    right = tmp_path / "right"
    left.write_bytes(b"abcdef")
    right.write_bytes(b"abcxef")
    with open(left, "rb") as fp_a, open(right, "rb") as fp_b:
        assert not ranges_equal(fp_a, 0, 6, fp_b, 0, 6)
        assert ranges_equal(fp_a, 0, 3, fp_b, 0, 3)


def test_conflict_when_value_is_same_but_bytes_differ(tmp_path):
    archive = Archive(str(tmp_path / "a"), stations=["B", "A"])
    try:
        archive.ingest("A", pack_report([]), confirm_to=9)
        archive.ingest("B", pack_report([(2, "B-2", {"k": 1})]), confirm_to=9)
        archive.seal_until(2)
        # 0xcd 00 02 decodes to 2 but is not the original encoding.
        different = (
            b"\x91\x93\xcd\x00\x02\xa3B-2\x81\xa1k\x01"
        )
        with pytest.raises(ItemConflictError):
            archive.ingest("B", different)
        assert archive.verify()
        from msgpack.archive.acceptance import check_volume

        assert check_volume(archive, 1)
    finally:
        archive.close()


def test_empty_report_still_advances_nothing_but_is_valid(tmp_path):
    archive = Archive(str(tmp_path / "a"), stations=["B", "A"])
    try:
        archive.ingest("A", pack_report([]), confirm_to=3)
        archive.ingest("B", pack_report([]), confirm_to=3)
        assert archive.confirmation("A") == 3
        assert archive.confirmation("B") == 3
        with pytest.raises(NothingToSealError):
            archive.seal_until(3)
    finally:
        archive.close()


def test_check_volume_matches_ranges_and_bytes(tmp_path):
    archive = Archive(str(tmp_path / "a"), stations=["B", "A"])
    try:
        archive.ingest("A", pack_report([]), confirm_to=9)
        archive.ingest(
            "B",
            pack_report([(2, "B-2", {"a": [1, 2], "b": "x"}), (4, "B-4", None)]),
            confirm_to=9,
        )
        volume = archive.seal_until(9)
        from msgpack.archive.acceptance import check_volume, iter_volume_members

        assert check_volume(archive, volume.volume_id)
        members = list(iter_volume_members(volume.path))
        assert [(start, end) for start, end, _ in members] == [
            (entry.volume_range.start, entry.volume_range.end)
            for entry in volume.entries
        ]
    finally:
        archive.close()


def test_reopened_batch_can_be_aborted(tmp_path):
    root = str(tmp_path / "a")
    archive = Archive(root, stations=["B", "A"])
    archive.ingest("B", pack_report([]), confirm_to=4)
    writer = archive.begin_batch("B", confirm_to=9)
    writer.feed(pack_report([(5, "B-5", 0)])[:4])
    archive.close()

    archive = Archive(root, stations=["B", "A"])
    try:
        archive.abort_batch()
        assert not archive.has_active_batch
        assert archive.confirmation("B") == 4
        result = archive.ingest("B", pack_report([(5, "B-5", 0)]), confirm_to=9)
        assert result.accepted_count == 1
    finally:
        archive.close()


def test_zero_length_batch_is_rejected_without_confirmation(tmp_path):
    archive = Archive(str(tmp_path / "a"), stations=["B", "A"])
    try:
        with pytest.raises(IncompleteBatchError):
            archive.ingest("A", b"", confirm_to=9)
        assert archive.confirmation("A") is None
    finally:
        archive.close()


def test_huge_integer_time_is_indexed_without_overflow(tmp_path):
    archive = Archive(str(tmp_path / "a"), stations=["B", "A"])
    huge = 2**63
    batch = b"\x91\x93\xcf" + huge.to_bytes(8, "big") + b"\xa1A\x01"
    try:
        result = archive.ingest("A", batch, confirm_to=huge)
        assert result.accepted_count == 1
        archive.confirm("B", huge)
        volume = archive.seal_until(huge)
        assert volume.entries[0].time == huge
        assert volume.seal_time == huge
        assert archive.verify()
    finally:
        archive.close()


def test_deeply_nested_body_is_rejected_as_format_error(tmp_path):
    from msgpack.archive import InvalidMessagePack

    archive = Archive(str(tmp_path / "a"), stations=["B", "A"])
    try:
        report = b"\x91\x93\x02\xa1x" + b"\x91" * 100000 + b"\x00"
        with pytest.raises(InvalidMessagePack):
            archive.ingest("A", report, confirm_to=9)
        assert archive.confirmation("A") is None
    finally:
        archive.close()
