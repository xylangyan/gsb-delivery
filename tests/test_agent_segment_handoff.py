"""Tests for versioned, segment-claim NDJSON handoff reading.

The scenarios mirror the quality-inspection handoff contract: byte segments
chosen by storage blocks may cut CRLF / UTF-8 bytes / long records; records
are owned by the segment holding their first original byte; segments finish
out of order; every outcome carries physical line, half-open byte interval
and volume version; claims confirm actual lines; re-claims only fill
unconfirmed lines; BOM at volume start differs from a mid-volume BOM; null is
a value while blank lines are confirmed-empty; over-wide/invalid records keep
their position and reason; signed resume positions are version-bound.
"""

import base64
import json

import pytest

import simdjson
from simdjson import segments as seg
from simdjson.segments import (
    BOM,
    Claim,
    RecordKind,
    ResumeCheckpoint,
    SegmentHandoff,
    StaleClaimError,
    Volume,
    build_handoff,
    read_all_segments,
    read_segment,
)

KEY = b"unit-test-signing-key"


def sample_one_payload():
    first = '{"seq":1,"city":"北京","msg":"汉字"}'.encode("utf-8")
    payload = (
        first
        + b"\r\n"          # first record + its CRLF
        + b"\n"            # blank physical line
        + b"null\n"        # JSON null is a real value
        + b'{"seq":4,"done":true}'  # final record, no trailing newline
    )
    han_start = first.index("汉".encode("utf-8"))
    cut_inside_hanzi = han_start + 1  # split a 3-byte UTF-8 sequence
    offsets = {
        "first": first,
        "l1_start": 0,
        "l1_end": len(first),
        "l1_term_end": len(first) + 2,
        "blank_start": len(first) + 2,
        "blank_end": len(first) + 2,
        "blank_term_end": len(first) + 3,
        "null_start": len(first) + 3,
        "null_end": len(first) + 7,
        "null_term_end": len(first) + 8,
        "last_start": len(first) + 8,
        "last_end": len(payload),
        "cut": cut_inside_hanzi,
    }
    return payload, offsets


def test_sample_one_boundary_cuts_hanzi_record_and_crlf():
    payload, off = sample_one_payload()
    cut = off["cut"]
    volume = Volume(payload, volume_id="vol-sample-1", boundaries=[cut])

    assert volume.segments[0].span == (0, cut)
    assert volume.segments[1].span == (cut, len(payload))
    # The cut is inside the first Chinese record, well before its CRLF ends.
    assert 0 < cut < off["l1_end"] < off["l1_term_end"]
    assert volume.owner_of_line[1] == 0
    assert volume.owner_of_line[2] == 1
    assert volume.owner_of_line[3] == 1
    assert volume.owner_of_line[4] == 1

    handoff = SegmentHandoff(volume, secret=KEY)
    first_claim = handoff.claim(0, worker="worker-first")
    later_claim = handoff.claim(1, worker="worker-later")

    assert [line.number for line in first_claim.pending_lines()] == [1]
    assert [line.number for line in later_claim.pending_lines()] == [2, 3, 4]

    # The later segment completes first, reading exactly its own lines.
    later_records = later_claim.run()
    assert [(record.line, record.kind) for record in later_records] == [
        (2, RecordKind.EMPTY.value),
        (3, RecordKind.VALUE.value),
        (4, RecordKind.VALUE.value),
    ]
    blank, null_record, last_record = later_records

    assert blank.is_empty and blank.value is None
    assert blank.span == (off["blank_start"], off["blank_end"])
    assert blank.volume_id == "vol-sample-1" and blank.segment == 1
    assert blank.claim_id == later_claim.claim_id

    # JSON null is a genuine value (kind=value, native None), not an empty line.
    assert null_record.is_value and null_record.value is None
    assert null_record.kind == "value"
    assert null_record.span == (off["null_start"], off["null_end"])
    assert null_record.segment == 1

    assert last_record.is_value
    assert last_record.value == {"seq": 4, "done": True}
    assert last_record.span == (off["last_start"], off["last_end"])
    assert last_record.end == len(payload)  # no trailing newline
    assert last_record.segment == 1

    # Out-of-order completion cannot release anything past the missing line 1.
    assert handoff.published == ()
    assert handoff.frontier_line == 0

    # The owning first segment reads subsequent bytes to finish line 1 + CRLF.
    first_records = first_claim.run()
    assert len(first_records) == 1
    first_record = first_records[0]
    assert first_record.is_value
    assert first_record.line == 1
    assert first_record.span == (off["l1_start"], off["l1_end"])
    assert first_record.parse_span == first_record.span
    assert first_record.value == {"seq": 1, "city": "北京", "msg": "汉字"}
    assert first_record.segment == 0
    assert first_record.volume_id == "vol-sample-1"
    assert first_claim.segment.end == cut < first_record.end

    published = handoff.published
    assert [record.line for record in published] == [1, 2, 3, 4]
    assert [record.kind for record in published] == [
        "value", "empty", "value", "value",
    ]
    assert published[0].value == {"seq": 1, "city": "北京", "msg": "汉字"}
    assert published[1].kind == "empty" and published[1].value is None
    assert published[2].kind == "value" and published[2].value is None
    assert published[3].value == {"seq": 4, "done": True}
    assert {record.line: record.segment for record in published} == {
        1: 0, 2: 1, 3: 1, 4: 1,
    }
    merged = handoff.merged_confirmed_ranges()
    assert len(merged) == 1
    assert (merged[0].first_line, merged[0].last_line) == (1, 4)
    assert merged[0].segments == (0, 1)
    assert merged[0].span == (0, len(payload))


@pytest.mark.parametrize("cut_offset", ["hanzi_byte", "hanzi_start", "l1_end", "crlf_middle", "after_crlf"])
def test_sample_one_every_boundary_alignment(cut_offset):
    payload, off = sample_one_payload()
    han = "汉".encode("utf-8")
    han_start = payload.index(han)
    crlf_pos = off["l1_end"]
    cuts = {
        "hanzi_byte": han_start + 1,
        "hanzi_start": han_start,
        "l1_end": crlf_pos,
        "crlf_middle": crlf_pos + 1,  # between CR and LF
        "after_crlf": off["l1_term_end"],
    }
    cut = cuts[cut_offset]
    by_segment, published = read_all_segments(
        payload, boundaries=[cut], volume_id="alignment"
    )
    assert sorted(by_segment) == [0, 1]
    assert [record.line for record in published] == [1, 2, 3, 4]
    assert published[0].value == {"seq": 1, "city": "北京", "msg": "汉字"}
    assert published[1].kind == "empty"
    assert published[2].kind == "value" and published[2].value is None
    assert published[3].value == {"seq": 4, "done": True}
    # Ownership always follows the first original byte of each line.
    volume = Volume(payload, boundaries=[cut])
    for record in published:
        assert record.segment == volume.owner_of_line[record.line]


def test_sample_two_oversized_record_then_same_numbered_new_version():
    long_content = b'{"id":1,"pad":"' + b"x" * 40 + b'"}'
    old_payload = long_content + b"\n"
    limit = 24
    cut = 12

    old_handoff = build_handoff(
        old_payload,
        volume_id="vol-60132-v1",
        segments=[(0, cut), (cut, len(old_payload))],
        max_record_bytes=limit,
        secret=KEY,
    )
    old_claim = old_handoff.claim(0, worker="old-worker")
    old_records = old_claim.run()
    assert len(old_records) == 1
    rejected = old_records[0]
    assert rejected.kind == RecordKind.REJECTED.value
    assert rejected.reason_code == "record_too_long"
    assert rejected.line == 1
    assert rejected.span == (0, len(long_content))
    assert rejected.segment == 0
    assert rejected.volume_id == "vol-60132-v1"
    assert "too long" in rejected.reason
    assert str(len(long_content)) in rejected.reason
    old_token = old_claim.token
    assert old_token.volume_id == "vol-60132-v1"
    assert old_token.belongs_to(old_handoff.volume)

    # The rejected outcome and its position stay readable after the version swap.
    assert old_handoff.record_for(1).reason_code == "record_too_long"
    assert old_handoff.record_for(1).span == (0, len(long_content))
    old_checkpoint = old_handoff.checkpoint(secret=KEY)

    new_content = b'{"id":1,"ok":true}'
    new_payload = new_content + b"\n"
    new_handoff = build_handoff(
        new_payload,
        volume_id="vol-60132-v2",
        segments=[(0, cut), (cut, len(new_payload))],
        max_record_bytes=limit,
        secret=KEY,
    )

    # An old claim certificate is scoped to the old volume only.
    assert not old_token.belongs_to(new_handoff.volume)
    with pytest.raises(StaleClaimError, match="vol-60132-v1"):
        new_handoff.reclaim_token(old_token)
    with pytest.raises(StaleClaimError, match="vol-60132-v1"):
        new_handoff.resume(old_checkpoint, KEY)

    # The same segment number (0) on the new version fills the original position.
    new_records = new_handoff.read_segment(0, worker="new-worker")
    assert len(new_records) == 1
    replacement = new_records[0]
    assert replacement.kind == RecordKind.VALUE.value
    assert replacement.value == {"id": 1, "ok": True}
    assert replacement.line == 1
    assert replacement.span == (0, len(new_content))
    assert replacement.segment == 0
    assert replacement.volume_id == "vol-60132-v2"

    # The old volume's determined order and provenance are untouched.
    old_published = old_handoff.published
    assert len(old_published) == 1
    assert old_published[0].is_rejected
    assert old_published[0].volume_id == "vol-60132-v1"
    assert old_published[0].segment == 0
    assert new_handoff.published[0].volume_id == "vol-60132-v2"


def test_confirmation_is_fine_grained_to_actual_lines():
    handoff = build_handoff(b"[1]\n[2]\n[3]\n", volume_id="ack")
    claim = handoff.claim(0, worker="ack-worker")
    records = [claim.process_line(number) for number in (1, 2, 3)]

    assert handoff.published == ()
    assert handoff.frontier_line == 0

    claim.confirm(records[0])
    assert [record.line for record in handoff.published] == [1]

    # Confirming line 3 while line 2 is unconfirmed does not jump the frontier.
    claim.confirm(records[2])
    assert [record.line for record in handoff.published] == [1]
    assert handoff.frontier_line == 1
    assert handoff.is_confirmed(3) and not handoff.is_confirmed(2)

    claim.confirm(records[1])
    assert [record.line for record in handoff.published] == [1, 2, 3]
    assert handoff.frontier_line == 3
    assert all(handoff.is_confirmed(line) for line in (1, 2, 3))


def test_reclaim_only_fills_unconfirmed_lines_and_merges_ranges():
    payload = b'{"a":1}\n\nnull\n"tail"'
    handoff = build_handoff(payload, volume_id="reclaim")

    first = handoff.claim(0, worker="thread-A")
    first_record = first.process_line(1)
    first.confirm(first_record)
    assert [line.number for line in first.pending_lines()] == [2, 3, 4]

    # Another thread re-claims the same segment; confirmed line 1 is skipped.
    second = handoff.claim(0, worker="thread-B")
    assert second.attempt == 2
    assert [line.number for line in second.pending_lines()] == [2, 3, 4]
    filled = second.run()
    assert [record.line for record in filled] == [2, 3, 4]

    merged = handoff.merged_confirmed_ranges()
    assert [(run.first_line, run.last_line) for run in merged] == [(1, 4)]
    ranges = handoff.confirmed_ranges()
    assert [(item.segment, item.first_line, item.last_line) for item in ranges] == [
        (0, 1, 4),
    ]
    ordered = handoff.published
    assert [(record.line, record.kind) for record in ordered] == [
        (1, "value"), (2, "empty"), (3, "value"), (4, "value"),
    ]
    assert ordered[3].value == "tail"
    # The re-claiming worker is recorded on the lines it actually processed.
    assert ordered[0].worker == "thread-A"
    assert {record.line: record.worker for record in ordered[1:]} == {
        2: "thread-B", 3: "thread-B", 4: "thread-B",
    }


def test_signed_resume_checkpoint_marks_exact_continuation():
    payload = b"[1]\n[2]\n[3]\n[4]\n"
    secret = b"resume-secret"
    handoff = build_handoff(payload, volume_id="resume", secret=secret)
    claim = handoff.claim(0, worker="first-pass")
    for number in (1, 2):
        claim.confirm(claim.process_line(number))

    checkpoint = handoff.checkpoint(secret=secret)
    assert checkpoint.volume_id == "resume"
    assert checkpoint.published_through == 2
    assert checkpoint.next_line == 3
    assert checkpoint.next_offset == payload.index(b"[3]")
    assert checkpoint.verify(secret)
    token = checkpoint.encode(secret)

    decoded = ResumeCheckpoint.decode(token, secret)
    assert decoded.next_line == 3
    assert decoded.next_offset == checkpoint.next_offset

    # Tampering or using the wrong key invalidates the signed position.
    envelope = json.loads(base64.urlsafe_b64decode(token + "=="))
    envelope["next_line"] = 99
    tampered = base64.urlsafe_b64encode(json.dumps(envelope).encode()).decode()
    with pytest.raises(seg.ResumeTokenError):
        ResumeCheckpoint.decode(tampered, secret)
    with pytest.raises(seg.ResumeTokenError):
        ResumeCheckpoint.decode(token, b"other-key")

    # Resuming the same coordinator continues exactly at line 3 and completes order.
    plan = handoff.resume(token, secret)
    assert plan.next_line == 3
    assert plan.next_offset == payload.index(b"[3]")
    resumed = plan.run(worker="second-pass")
    assert [record.line for record in resumed] == [3, 4]
    assert [record.line for record in handoff.published] == [1, 2, 3, 4]
    assert all(record.segment == 0 for record in handoff.published)

    # A fresh coordinator can attach the earlier provenanced values and resume,
    # reproducing the full traceable publish order without re-parsing old lines.
    fresh = build_handoff(payload, volume_id="resume", secret=secret)
    history = [handoff.record_for(number) for number in (1, 2)]
    fresh.attach_records(history)
    fresh_plan = fresh.resume(token, secret)
    fresh_records = fresh_plan.run(worker="fresh-resume")
    assert [record.line for record in fresh_records] == [3, 4]
    assert [record.line for record in fresh.published] == [1, 2, 3, 4]
    assert fresh.published[0].value == [1]
    assert fresh.published[2].worker == "fresh-resume"


def test_bom_at_volume_start_is_framing_mid_volume_bom_is_rejected():
    payload = BOM + b"[1]\n[2]\n" + BOM + b"[3]\n"
    handoff = build_handoff(payload, volume_id="bom-volume")
    _, published = handoff.process_all()
    by_line = {record.line: record for record in published}

    first = by_line[1]
    assert first.is_value and first.value == [1]
    assert first.span == (0, len(BOM) + 3)  # BOM + '[1]'
    assert first.parse_span.start == len(BOM)
    assert first.parse_span.end == len(BOM) + 3

    assert by_line[2].is_value and by_line[2].value == [2]

    middle = by_line[3]
    assert middle.is_rejected
    assert middle.reason_code == "unexpected_bom"
    bom_offset = payload.index(BOM, 1)
    assert middle.start == bom_offset
    assert middle.span == (bom_offset, bom_offset + len(BOM) + 3)
    assert "BOM" in middle.reason


def test_invalid_and_oversized_lines_keep_position_and_later_records_process():
    payload = b"[1]\n{broken json}\n[3]\n"
    handoff = build_handoff(payload, volume_id="bad-lines")
    _, published = handoff.process_all()
    assert [record.line for record in published] == [1, 2, 3]

    good_first, bad, good_last = published
    assert good_first.value == [1]
    assert bad.is_rejected and bad.reason_code == "invalid_json"
    bad_start = payload.index(b"{broken json}")
    bad_newline = payload.index(b"\n", bad_start)
    assert bad.span == (bad_start, bad_newline)
    assert bad.start == bad_start
    last_start = payload.index(b"[3]")
    last_newline = payload.index(b"\n", last_start)
    assert good_last.value == [3]
    assert good_last.span == (last_start, last_newline)

    # A rejected line inside an earlier segment does not stop later segments.
    multi = build_handoff(
        b'{"ok":1}\n{"bad":\n[2]\n',
        volume_id="resync",
        boundaries=[10],
    )
    by_segment, ordered = multi.process_all()
    lines = {record.line: record for record in ordered}
    assert lines[1].is_value
    assert lines[2].is_rejected  # '{"bad":' is an incomplete/invalid line
    assert lines[3].is_value and lines[3].value == [2]
    assert by_segment[1] and by_segment[1][0].line == 3


def test_empty_and_whitespace_only_lines_advance_coverage():
    payload = b"\n   \t\r\n\t\n[1]\n"
    handoff = build_handoff(payload, volume_id="blanks")
    _, published = handoff.process_all()
    kinds = [(record.line, record.kind) for record in published]
    assert kinds == [
        (1, "empty"),
        (2, "empty"),  # spaces/tabs/CR line
        (3, "empty"),  # tab-only
        (4, "value"),
    ]
    assert all(record.span.start >= 0 and record.span.end >= record.span.start for record in published)
    assert published[-1].value == [1]


def test_block_source_makes_each_storage_block_a_segment():
    blocks = [b'{"a":1}\r', b'\n{"b":', b"2}\n"]
    volume = Volume.from_blocks(blocks, volume_id="blocks")
    assert [segment.span for segment in volume.segments] == [
        (0, 8), (8, 14), (14, 17),
    ]
    handoff = SegmentHandoff(volume)
    _, published = handoff.process_all()
    assert [(record.line, record.value, record.segment) for record in published] == [
        (1, {"a": 1}, 0),
        (2, {"b": 2}, 1),
    ]
    # The CRLF and the second record both cross storage-block boundaries.
    assert volume.line(1).terminator == b"\r\n"
    assert volume.owner_of_line[2] == 1


def test_threaded_segments_complete_out_of_order_with_stable_order():
    records = []
    lines = []
    for index in range(120):
        if index % 17 == 0:
            lines.append(b"")
        elif index % 13 == 0:
            lines.append(b"null")
        else:
            lines.append(json.dumps({"i": index, "han": "汉字"}, ensure_ascii=False).encode())
    payload = b"\n".join(lines) + b"\n"
    boundaries = sorted({
        len(payload) // 8,
        len(payload) // 4,
        3 * len(payload) // 8,
        len(payload) // 2,
        5 * len(payload) // 8,
        3 * len(payload) // 4,
        7 * len(payload) // 8,
    })
    handoff = build_handoff(payload, volume_id="threaded", boundaries=boundaries)
    by_segment, published = handoff.process_all(max_workers=8)

    assert sorted(by_segment) == [segment.index for segment in handoff.volume.segments]
    assert [record.line for record in published] == list(range(1, len(handoff.volume.lines) + 1))
    volume = handoff.volume
    for record in published:
        assert record.volume_id == "threaded"
        assert record.segment == volume.owner_of_line[record.line]
        line = volume.line(record.line)
        content = volume.line_bytes(line).strip()
        if not content:
            assert record.kind == "empty"
        elif content == b"null":
            assert record.kind == "value" and record.value is None
        else:
            assert record.kind == "value"
            assert record.value == json.loads(content.decode("utf-8"))


def test_alias_modules_and_package_exports_point_to_same_implementation():
    import simdjson.handoff
    import simdjson.claims
    import simdjson.ndjson
    import simdjson.ndjson_segments
    import simdjson.segment
    import simdjson.segment_claim
    import simdjson.segment_handoff
    import simdjson.segment_reader

    for module in (
        simdjson.segment,
        simdjson.handoff,
        simdjson.segment_handoff,
        simdjson.segment_reader,
        simdjson.segment_claim,
        simdjson.claims,
        simdjson.ndjson_segments,
        simdjson.ndjson,
    ):
        assert module.SegmentHandoff is SegmentHandoff
        assert module.Record is seg.Record
        assert module.ResumeCheckpoint is ResumeCheckpoint

    assert simdjson.SegmentHandoff is SegmentHandoff
    assert simdjson.Volume is Volume
    assert simdjson.Record is seg.Record
    assert simdjson.read_segment is read_segment
    assert simdjson.build_handoff is build_handoff
    assert seg.SegmentReader is SegmentHandoff
    assert seg.ResumeToken is ResumeCheckpoint
    assert seg.LineRecord is seg.Record
    assert isinstance(claim_segment := simdjson.claim_segment(b"[1]\n", 0), Claim)
    assert claim_segment.run()[0].value == [1]


def test_one_shot_read_segment_helper():
    records = read_segment(
        b'{"x":1}\nnull\n',
        0,
        volume_id="one-shot",
        worker="solo",
    )
    assert [(record.line, record.kind, record.value) for record in records] == [
        (1, "value", {"x": 1}),
        (2, "value", None),
    ]
    assert records[0].span == (0, 7)
    assert records[1].span == (8, 12)


def test_order_records_sorts_by_line():
    payload = b"[1]\n[2]\n[3]\n"
    handoff = build_handoff(payload)
    claim = handoff.claim(0)
    records = [claim.process_line(n) for n in (3, 1, 2)]
    ordered = seg.order_records(records)
    assert [record.line for record in ordered] == [1, 2, 3]


def test_functional_helper_line_span_and_publish_callback():
    payload = b'{"a":1}\r\n[2]\n'
    ordered = simdjson.read_segmented_ndjson(payload, volume_id="helper")
    assert [(record.line, record.value) for record in ordered] == [
        (1, {"a": 1}), (2, [2]),
    ]
    assert ordered[0].span == (0, 7)
    assert ordered[0].line_span == (0, 9)  # includes CRLF
    assert ordered[1].line_span == (9, 13)  # '[2]\n'

    events = []
    handoff = build_handoff(payload, volume_id="callback", on_publish=events.append)
    assert [record.line for record in handoff.read_all()] == [1, 2]
    assert [record.line for record in events] == [1, 2]
    assert handoff.publish()[0].value == {"a": 1}


def test_empty_volume_handoff_is_well_formed():
    handoff = build_handoff(b"", volume_id="empty-volume")
    assert len(handoff.volume.lines) == 0
    assert [segment.index for segment in handoff.volume.segments] == [0]
    by_segment, published = handoff.process_all()
    assert by_segment == {0: []}
    assert published == ()
    checkpoint = handoff.checkpoint(secret=KEY)
    assert checkpoint.next_line == 1
    assert checkpoint.next_offset == 0
    plan = handoff.resume(checkpoint.encode(KEY), KEY)
    assert plan.run() == []
