"""
Tests for the segmented two-receiver delivery API.

These tests encode the handoff scenarios from the GSB1109 task: the exact
25-byte U+1F517/U+E000 fixture with the 8/5/3 lead checkpoint, pause and
resume, explicit path exit, the last-byte-pending range, prefix legality at
cut points, late out-of-domain integer retention, bounded streaming memory,
and API/alias compatibility.
"""

from __future__ import annotations

import hashlib
import json
import random
import tracemalloc
from io import BytesIO

import pytest

import rfc8785
import rfc8785._delivery as delivery
from rfc8785 import (
    DeliverySession,
    DeliveryStalled,
    DeliveryStatus,
    IntegerDomainError,
    PathReceipt,
    PathStatus,
    ReceiverExited,
    canonical_chunks,
    deliver,
)

SMALL_DOC = {"\U0001f517": "中", "\ue000": True}
SMALL_BYTES = b'{"\xf0\x9f\x94\x97":"\xe4\xb8\xad","\xee\x80\x80":true}'
assert rfc8785.dumps(SMALL_DOC) == SMALL_BYTES
assert len(SMALL_BYTES) == 25


class RecordingSink:
    """A receiver that accepts every offered byte and stores the prefix."""

    def __init__(self) -> None:
        self.buffer = bytearray()
        self.accepted = 0
        self.write_calls = 0

    def write(self, data: bytes) -> int:
        self.write_calls += 1
        self.buffer.extend(data)
        self.accepted += len(data)
        return len(data)


class CapacitySink:
    """A receiver that accepts at most ``cap`` bytes in total, then is busy."""

    def __init__(self, cap: int) -> None:
        self.cap = cap
        self.buffer = bytearray()
        self.accepted = 0
        self.write_calls = 0

    def write(self, data: bytes) -> int:
        self.write_calls += 1
        count = min(len(data), max(0, self.cap - self.accepted))
        self.buffer.extend(data[:count])
        self.accepted += count
        return count


class ScriptedSink:
    """A receiver whose per-write acceptance counts follow a script."""

    def __init__(self, limits: list[int | None]) -> None:
        self.limits = limits
        self.calls = 0
        self.buffer = bytearray()
        self.accepted = 0

    def write(self, data: bytes) -> int:
        index = self.calls
        self.calls += 1
        limit = self.limits[index] if index < len(self.limits) else None
        count = len(data) if limit is None else min(len(data), limit)
        self.buffer.extend(data[:count])
        self.accepted += count
        return count


class RaisingExitSink:
    """A receiver that leaves explicitly on its second write."""

    def __init__(self) -> None:
        self.calls = 0
        self.buffer = bytearray()
        self.accepted = 0

    def write(self, data: bytes) -> int:
        self.calls += 1
        if self.calls == 2:
            raise ReceiverExited("device unplugged")
        self.buffer.extend(data)
        self.accepted += len(data)
        return len(data)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_small_fixture_matches_native_canonical_bytes() -> None:
    assert len(SMALL_BYTES) == 25
    assert SMALL_BYTES[0:8] == b'{"\xf0\x9f\x94\x97":'
    assert SMALL_BYTES[0:5] == b'{"\xf0\x9f\x94'
    assert SMALL_BYTES[2:5] == b"\xf0\x9f\x94"
    assert SMALL_BYTES[5] == 0x97


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 5, 7, 8, 16, 64, 4096])
def test_canonical_chunks_reproduce_dumps(chunk_size: int) -> None:
    chunks = list(canonical_chunks(SMALL_DOC, chunk_size=chunk_size))
    assert b"".join(chunks) == SMALL_BYTES
    assert all(len(chunk) <= chunk_size for chunk in chunks)
    assert chunks[-1]


@pytest.mark.parametrize("name", ["arrays", "french", "structures", "unicode", "values", "weird"])
def test_canonical_chunks_match_asset_vectors(vector, name: str) -> None:
    input_bytes, expected_output, expected_hex = vector(name)
    tree = json.loads(input_bytes)
    streamed = b"".join(canonical_chunks(tree, chunk_size=37))
    assert streamed == expected_output == expected_hex
    assert b"".join(canonical_chunks(tree)) == rfc8785.dumps(tree)


def test_canonical_chunks_cover_all_value_kinds_and_enums() -> None:
    from enum import IntEnum

    class Color(IntEnum):
        RED = 1
        GREEN = 2

    tree = {
        "none": None,
        "yes": True,
        "no": False,
        "int": 9007199254740991,
        "enum": Color.GREEN,
        "float": 333333333.3333333,
        "negzero": -0.0,
        "str": 'a\nb\tc\r\f\b"\\\u0001中\U0001f517',
        "list": [1, "x", [2, 3], (4, 5)],
        "empty_list": [],
        "empty_dict": {},
    }
    assert b"".join(canonical_chunks(tree, chunk_size=11)) == rfc8785.dumps(tree)


def test_canonical_chunks_random_trees_equivalent() -> None:
    rng = random.Random(62429)

    def make_tree(depth: int) -> object:
        if depth <= 0:
            kind = rng.randrange(5)
            if kind == 0:
                return rng.choice([None, True, False])
            if kind == 1:
                return rng.randint(-(10**12), 10**12)
            if kind == 2:
                return rng.choice([0.0, -0.0, 1.5, 1e23, 0.000001, 3.14159])
            return "".join(rng.choice('abc中🔗\n\t"\\\x01') for _ in range(rng.randrange(0, 24)))
        kind = rng.randrange(3)
        if kind == 0:
            return [make_tree(depth - 1) for _ in range(rng.randrange(0, 5))]
        if kind == 1:
            return tuple(make_tree(depth - 1) for _ in range(rng.randrange(0, 4)))
        keys = ["a", "b", "中", "🔗", "", "k\n", 'q"']
        return {rng.choice(keys): make_tree(depth - 1) for _ in range(rng.randrange(1, 5))}

    for _ in range(40):
        tree = make_tree(4)
        assert b"".join(canonical_chunks(tree, chunk_size=rng.choice([1, 3, 16, 256]))) == (
            rfc8785.dumps(tree)
        )


def test_featured_8_5_3_checkpoint_then_resume() -> None:
    front = CapacitySink(8)
    back = CapacitySink(5)
    session = DeliverySession(
        SMALL_DOC, {"front": front, "back": back}, lead=3, document_id="GSB1109-62429"
    )

    for _ in range(3):
        report = session.pump()

    assert front.accepted == 8
    assert back.accepted == 5
    assert report.lead == 3
    assert report.gap == 3

    front_receipt = report.receipt("front")
    back_receipt = report.receipt("back")
    assert front_receipt.accepted == 8
    assert back_receipt.accepted == 5
    assert front_receipt.received_range.as_tuple() == (0, 8)
    assert back_receipt.received_range.as_tuple() == (0, 5)
    assert bytes(front.buffer) == SMALL_BYTES[:8]
    assert bytes(back.buffer) == SMALL_BYTES[:5]
    # The background stop is cut inside the U+1F517 key's UTF-8 sequence.
    assert bytes(back.buffer) == b'{"\xf0\x9f\x94'
    assert back_receipt.status is PathStatus.ACTIVE
    assert front_receipt.status is PathStatus.ACTIVE
    assert report.status is DeliveryStatus.RUNNING
    # The single traversal has produced the whole document and its digest,
    # but no partial path receives a completion digest yet.
    assert report.digest == sha256_hex(SMALL_BYTES)
    assert front_receipt.digest is None
    assert back_receipt.digest is None

    # Pausing and pumping again changes nothing at the saturated lead window.
    session.pause()
    paused_report = session.pump()
    assert front.accepted == 8 and back.accepted == 5
    assert paused_report.status is DeliveryStatus.RUNNING
    session.resume()

    # Both devices become writable again and continue from their own prefixes.
    front.cap = 25
    back.cap = 25
    final_report = session.run()

    assert final_report.status is DeliveryStatus.COMPLETED
    assert front.accepted == 25 and back.accepted == 25
    assert bytes(front.buffer) == SMALL_BYTES
    assert bytes(back.buffer) == SMALL_BYTES
    assert final_report.receipt("front").status is PathStatus.COMPLETED
    assert final_report.receipt("back").status is PathStatus.COMPLETED
    expected_digest = sha256_hex(SMALL_BYTES)
    assert final_report.digest == expected_digest
    assert final_report.receipt("front").digest == expected_digest
    assert final_report.receipt("back").digest == expected_digest
    assert final_report.total == 25
    assert session.total == 25
    # The two final copies cross-check exactly against ordinary dumps.
    assert bytes(front.buffer) == rfc8785.dumps(SMALL_DOC)
    assert bytes(back.buffer) == rfc8785.dumps(SMALL_DOC)
    assert json.loads(json.dumps(final_report.to_dict(), ensure_ascii=False))["gap"] == 0


def test_lead_invariant_holds_under_scripted_short_writes() -> None:
    rng = random.Random(7)
    for trial in range(30):
        lead = rng.choice([1, 2, 3, 5, 8])
        front = ScriptedSink([rng.randrange(0, 9) for _ in range(12)])
        back = ScriptedSink([rng.randrange(0, 9) for _ in range(12)])
        session = DeliverySession(SMALL_DOC, {"front": front, "back": back}, lead=lead)
        for _ in range(40):
            report = session.pump()
            cursors = [r.accepted for r in report.receipts.values()]
            assert max(cursors) - min(cursors) <= lead
            assert bytes(front.buffer) == SMALL_BYTES[: front.accepted]
            assert bytes(back.buffer) == SMALL_BYTES[: back.accepted]
            if report.status is not DeliveryStatus.RUNNING:
                break
        # Scripts eventually run out of limits and default to accepting all;
        # with enough pumps both paths must converge to the full document.
        final = session.run(max_pumps=200)
        assert final.status is DeliveryStatus.COMPLETED
        assert front.accepted == 25 and back.accepted == 25
        assert bytes(front.buffer) == SMALL_BYTES
        assert bytes(back.buffer) == SMALL_BYTES


def test_zero_accept_busy_device_blocks_fast_path_beyond_lead() -> None:
    busy = CapacitySink(0)
    fast = CapacitySink(25)
    session = DeliverySession(SMALL_DOC, {"busy": busy, "fast": fast}, lead=3)
    for _ in range(5):
        report = session.pump()
    assert busy.accepted == 0
    assert fast.accepted <= 3
    assert report.gap == fast.accepted - busy.accepted <= 3
    # The fast path cannot write past slow(0) + lead(3).
    assert fast.accepted == 3

    busy.cap = 25
    final = session.run()
    assert final.status is DeliveryStatus.COMPLETED
    assert busy.accepted == 25 and fast.accepted == 25


def test_one_path_explicitly_exits_other_continues() -> None:
    front = RecordingSink()
    back = RecordingSink()
    session = DeliverySession(SMALL_DOC, {"front": front, "back": back}, lead=3)
    for _ in range(2):
        session.pump()
    assert front.accepted == 6 and back.accepted == 6

    receipt = session.exit_path("front", reason="receiver powered off")
    assert receipt.status is PathStatus.EXITED
    assert receipt.accepted == 6
    assert receipt.exit_reason == "receiver powered off"
    assert bytes(front.buffer) == SMALL_BYTES[:6]

    final = session.run()
    assert final.status is DeliveryStatus.COMPLETED
    exited = final.receipt("front")
    continuing = final.receipt("back")
    assert exited.status is PathStatus.EXITED
    assert exited.accepted == 6
    assert exited.digest is None
    assert continuing.status is PathStatus.COMPLETED
    assert continuing.accepted == 25
    assert continuing.digest == sha256_hex(SMALL_BYTES)
    assert bytes(back.buffer) == SMALL_BYTES
    assert bytes(front.buffer) == SMALL_BYTES[:6]

    # Idempotent exit and descriptive alias methods refer to the same operation.
    again = session.exit_path("front")
    assert again.status is PathStatus.EXITED
    assert DeliverySession.close_path is DeliverySession.exit_path
    assert DeliverySession.stop_path is DeliverySession.exit_path
    assert DeliverySession.abort_path is DeliverySession.exit_path
    assert DeliverySession.withdraw_path is DeliverySession.exit_path
    aliased = session.abort_path("front")
    assert aliased.status is PathStatus.EXITED
    # A completed path keeps its successful receipt; exiting it retroactively
    # must not rewrite the completion record.
    assert session.report().receipt("back").status is PathStatus.COMPLETED


def test_receiver_raising_exit_marks_path_exited() -> None:
    leaving = RaisingExitSink()
    staying = RecordingSink()
    session = DeliverySession(SMALL_DOC, {"leaving": leaving, "staying": staying}, lead=3)
    final = session.run()
    assert final.receipt("leaving").status is PathStatus.EXITED
    assert "device unplugged" in (final.receipt("leaving").exit_reason or "")
    assert final.receipt("leaving").accepted == 3
    assert final.receipt("staying").status is PathStatus.COMPLETED
    assert staying.accepted == 25


def test_receiver_marker_attribute_marks_exited() -> None:
    class MarkerSink(RecordingSink):
        rfc8785_exited = True

    marked = MarkerSink()
    other = RecordingSink()
    session = DeliverySession(SMALL_DOC, {"marked": marked, "other": other}, lead=16)
    report = session.pump()
    assert report.receipt("marked").status is PathStatus.EXITED
    assert report.receipt("marked").exit_reason
    final = session.run()
    assert final.receipt("other").status is PathStatus.COMPLETED


def test_last_byte_pending_reports_actual_range_then_completes() -> None:
    short = CapacitySink(24)
    full = RecordingSink()
    session = DeliverySession(SMALL_DOC, {"short": short, "full": full}, lead=10**9)

    for _ in range(3):
        report = session.pump()

    short_receipt = report.receipt("short")
    assert short.accepted == 24
    assert short_receipt.accepted == 24
    assert short_receipt.received_range == delivery.ByteRange(0, 24)
    assert short_receipt.received_range.as_tuple() == (0, 24)
    assert not short_receipt.complete
    assert short_receipt.status is PathStatus.ACTIVE
    assert bytes(short.buffer) == SMALL_BYTES[:24]
    assert SMALL_BYTES[24:25] == b"}"
    assert report.receipt("full").status is PathStatus.COMPLETED
    assert report.status is DeliveryStatus.RUNNING
    assert report["short"].received_range.length == 24
    assert report[0].name == "short"

    short.cap = 25
    final = session.run()
    assert final.status is DeliveryStatus.COMPLETED
    assert final.receipt("short").status is PathStatus.COMPLETED
    assert final.receipt("short").accepted == 25
    assert bytes(short.buffer) == SMALL_BYTES
    assert final.receipt("short").digest == sha256_hex(SMALL_BYTES)


@pytest.mark.parametrize("cut", list(range(26)))
def test_prefix_cuts_inside_key_remain_exact_prefixes(cut: int) -> None:
    first = CapacitySink(cut)
    second = CapacitySink(cut)
    session = DeliverySession(SMALL_DOC, {"first": first, "second": second}, lead=10**9)
    report = session.pump()
    assert bytes(first.buffer) == SMALL_BYTES[:cut]
    assert bytes(second.buffer) == SMALL_BYTES[:cut]
    assert report.receipt("first").received_range.as_tuple() == (0, cut)


ESCAPE_DOC = {"k\n\t": 'a\nb\tc中"\\', "n": 42}
ESCAPE_BYTES = rfc8785.dumps(ESCAPE_DOC)


@pytest.mark.parametrize("cut", list(range(len(ESCAPE_BYTES) + 1)))
def test_prefix_cuts_inside_escapes_and_leaves_remain_exact(cut: int) -> None:
    first = CapacitySink(cut)
    second = CapacitySink(cut)
    session = DeliverySession(
        ESCAPE_DOC, {"first": first, "second": second}, lead=10**9, chunk_size=3
    )
    for _ in range(200):
        session.pump()
        if first.accepted == cut and second.accepted == cut:
            break
    assert bytes(first.buffer) == ESCAPE_BYTES[:cut]
    assert bytes(second.buffer) == ESCAPE_BYTES[:cut]


def test_cut_positions_inside_escape_sequence_are_split() -> None:
    canonical = rfc8785.dumps({"s": "\x01"})
    escape_start = canonical.index(b"\\u0001")
    assert escape_start > 0
    for cut in range(escape_start + 1, escape_start + 6):
        sink = CapacitySink(cut)
        session = DeliverySession({"s": "\x01"}, {"p": sink}, lead=10**9)
        session.pump()
        assert bytes(sink.buffer) == canonical[:cut]
        assert sink.accepted == cut


def test_late_out_of_domain_integer_retains_prefix_and_reason() -> None:
    bad_doc = {"aaa": "x" * 24, "zzz": 2**53 + 1}

    reference_sink = RecordingSink()
    with pytest.raises(IntegerDomainError, match="9007199254740993"):
        rfc8785.dump(bad_doc, reference_sink)
    produced_prefix = bytes(reference_sink.buffer)
    assert produced_prefix.endswith(b'":"') or produced_prefix.endswith(b":")
    assert len(produced_prefix) > 10

    front = RecordingSink()
    back = RecordingSink()
    session = DeliverySession(
        bad_doc,
        {"front": front, "back": back},
        lead=10**9,
        chunk_size=8,
        document_id="bad-doc",
    )
    report = session.run()

    assert report.status is DeliveryStatus.FAILED
    assert isinstance(report.error, IntegerDomainError)
    assert "9007199254740993" in str(report.error)
    assert report.digest is None
    assert report.total is None
    assert report.produced == len(produced_prefix)
    assert front.accepted == len(produced_prefix)
    assert back.accepted == len(produced_prefix)
    assert front.accepted > 0
    assert bytes(front.buffer) == produced_prefix
    assert bytes(back.buffer) == produced_prefix
    for receipt in report.receipts.values():
        assert receipt.status is PathStatus.FAILED
        assert isinstance(receipt.error, IntegerDomainError)
        assert receipt.digest is None
        assert receipt.accepted == len(produced_prefix)

    snapshot = json.loads(json.dumps(report.to_dict(), ensure_ascii=False))
    assert snapshot["status"] == "failed"
    assert snapshot["error"]["type"] == "IntegerDomainError"
    assert snapshot["receipts"]["front"]["accepted"] == len(produced_prefix)


def test_failed_document_receipt_is_not_reused_by_next_document() -> None:
    book = rfc8785.ReconciliationBook(lead=3)
    bad = {"late": "y" * 16, "bad": 2**53 + 1}
    bad_front = RecordingSink()
    bad_back = RecordingSink()
    bad_session = book.open_document(
        bad, {"front": bad_front, "back": bad_back}, document_id="entry-1"
    )
    bad_report = book.run_document(bad_session)
    assert bad_report.status is DeliveryStatus.FAILED
    assert bad_report.digest is None

    good_front = RecordingSink()
    good_back = RecordingSink()
    good_report = book.deliver_document(
        SMALL_DOC,
        {"front": good_front, "back": good_back},
        document_id="entry-2",
    )
    assert good_report.status is DeliveryStatus.COMPLETED
    assert good_report.digest == sha256_hex(SMALL_BYTES)
    assert good_report.receipt("front").digest == sha256_hex(SMALL_BYTES)
    assert good_report.error is None
    assert good_report.document_id == "entry-2"
    assert len(book) == 2
    assert len(book.reports) == 2
    assert book.sessions[0] is bad_session
    assert book.reports[0] is bad_report


def test_streaming_memory_is_bounded_for_huge_string() -> None:
    huge = "A" * 8_000_000
    tree = {"big": huge}

    # Session with a busy receiver and an explicit pending cap.
    busy = CapacitySink(0)
    fast = RecordingSink()
    session = DeliverySession(
        tree,
        {"busy": busy, "fast": fast},
        lead=10**9,
        chunk_size=4096,
        max_pending_bytes=4096,
    )
    tracemalloc.start()
    for _ in range(12):
        session.pump()
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert session.pending_bytes <= session.max_pending_bytes + 8192
    assert peak < 1_000_000
    assert busy.accepted == 0

    # Chunk iterator streams the huge string with bounded extra memory and a
    # correct incremental digest (compared against the ordinary dumps hash).
    expected_digest = sha256_hex(rfc8785.dumps(tree))
    hasher = hashlib.sha256()
    tracemalloc.start()
    for chunk in canonical_chunks(tree, chunk_size=4096):
        hasher.update(chunk)
    _, chunk_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert hasher.hexdigest() == expected_digest
    assert chunk_peak < 1_000_000


def test_huge_escaping_string_also_keeps_bounded_buffer() -> None:
    huge = "\x00" * 2_000_000
    tree = {"escaped": huge}
    expected = rfc8785.dumps(tree)
    hasher = hashlib.sha256()
    total = 0
    for chunk in canonical_chunks(tree, chunk_size=2048):
        hasher.update(chunk)
        total += len(chunk)
    assert total == len(expected)
    assert hasher.hexdigest() == sha256_hex(expected)
    # Every chunk respects the requested maximum.
    chunks = canonical_chunks(tree, chunk_size=2048)
    assert all(len(chunk) <= 2048 for chunk in chunks)


def test_deliver_one_shot_helper() -> None:
    front = RecordingSink()
    back = RecordingSink()
    report = deliver(SMALL_DOC, {"front": front, "back": back}, lead=3)
    assert report.status is DeliveryStatus.COMPLETED
    assert bytes(front.buffer) == SMALL_BYTES
    assert bytes(back.buffer) == SMALL_BYTES
    assert report.digest == sha256_hex(SMALL_BYTES)


def test_deliver_captures_failure_without_raising() -> None:
    report = deliver({"bad": 2**53}, {"a": RecordingSink()})
    assert report.status is DeliveryStatus.FAILED
    assert isinstance(report.error, IntegerDomainError)


def test_receiver_specification_forms_and_aliases() -> None:
    sink_a = RecordingSink()
    sink_b = RecordingSink()

    mapping_session = DeliverySession(SMALL_DOC, {"front": sink_a, "back": sink_b}, lead=3)
    assert mapping_session.path_names == ["front", "back"]
    mapping_report = mapping_session.run()
    assert mapping_report.completed

    sequence_session = DeliverySession(SMALL_DOC, [RecordingSink(), RecordingSink()], lead=3)
    assert sequence_session.path_names == ["front", "back"]
    assert sequence_session.run().completed

    pair_session = DeliverySession(
        SMALL_DOC, [("device-a", RecordingSink()), ("device-b", RecordingSink())], lead=3
    )
    assert pair_session.path_names == ["device-a", "device-b"]
    assert pair_session.run().completed

    kwargs_session = DeliverySession(SMALL_DOC, front=RecordingSink(), back=RecordingSink(), lead=3)
    assert kwargs_session.path_names == ["front", "back"]
    assert kwargs_session.run().completed

    single_session = DeliverySession(SMALL_DOC, RecordingSink())
    assert single_session.path_names == ["front"]
    assert single_session.run().completed

    three_session = DeliverySession(SMALL_DOC, [RecordingSink()] * 3, lead=3)
    assert three_session.path_names == ["front", "back", "receiver-2"]
    assert three_session.run().completed

    # Public submodule and package aliases refer to the same implementation.
    import rfc8785.delivery as delivery_module

    assert delivery_module.DeliverySession is DeliverySession
    assert rfc8785.Delivery is DeliverySession
    assert rfc8785.SegmentedDelivery is DeliverySession
    assert rfc8785.SegmentedPusher is DeliverySession
    assert rfc8785.DeliveryReceipt is PathReceipt
    assert rfc8785.Receipt is PathReceipt
    assert rfc8785.ReconciliationBook is delivery.DeliveryBook
    assert rfc8785.iter_canonical_chunks is canonical_chunks
    assert rfc8785.dumps_segments is canonical_chunks
    assert rfc8785.segmented_dumps is canonical_chunks
    assert rfc8785.push_delivery is deliver
    assert rfc8785.run_delivery is deliver
    assert rfc8785.Receiver is delivery.ByteReceiver
    assert rfc8785.open_delivery is delivery.open_delivery
    assert rfc8785.segmented_delivery is delivery.open_delivery
    assert rfc8785.SegmentedPushSession is DeliverySession

    import rfc8785.segmented as segmented_module

    assert segmented_module.DeliverySession is DeliverySession
    assert segmented_module.SegmentedDelivery is DeliverySession
    assert segmented_module.segmented_dumps is canonical_chunks
    assert segmented_module.ReconciliationBook is rfc8785.DeliveryBook

    # Driving method aliases all advance one round.
    alias_session = DeliverySession(SMALL_DOC, {"p": RecordingSink()}, lead=10**9)
    assert alias_session.step().status is DeliveryStatus.COMPLETED
    advance_session = DeliverySession(SMALL_DOC, {"p": RecordingSink()}, lead=10**9)
    assert advance_session.advance().status is DeliveryStatus.COMPLETED
    push_session = DeliverySession(SMALL_DOC, {"p": RecordingSink()}, lead=10**9)
    assert push_session.push().status is DeliveryStatus.COMPLETED
    drive_session = DeliverySession(SMALL_DOC, {"p": RecordingSink()}, lead=10**9)
    assert drive_session.drive().status is DeliveryStatus.COMPLETED

    # Factory form.
    factory_session = rfc8785.open_delivery(SMALL_DOC, {"p": RecordingSink()}, lead=10**9)
    assert factory_session.run().status is DeliveryStatus.COMPLETED


def test_option_keyword_aliases_resolve_to_same_limits() -> None:
    sink = CapacitySink(5)
    session = DeliverySession(
        SMALL_DOC,
        {"back": sink},
        lead_bytes=3,
        block_size=7,
        buffer_size=11,
        digest="sha256",
        doc_id="alias-doc",
    )
    assert session.lead == 3
    assert session.chunk_size == 7
    assert session.max_pending_bytes == 11
    assert session.document_id == "alias-doc"
    assert session._digest_name == "sha256"
    for _ in range(6):
        session.pump()
    assert sink.accepted == 5
    assert session.report().gap == 0

    report = deliver(
        SMALL_DOC,
        {"p": RecordingSink()},
        max_lead=10**9,
        segment_size=16,
        max_buffer=4096,
        digest="sha256",
        doc_id="deliver-alias",
    )
    assert report.status is DeliveryStatus.COMPLETED
    assert report.document_id == "deliver-alias"

    pending_session = DeliverySession(SMALL_DOC, {"p": RecordingSink()}, pending_limit=2048)
    assert pending_session.max_pending_bytes == 2048
    assert pending_session.run().status is DeliveryStatus.COMPLETED

    lead_alias_session = DeliverySession(SMALL_DOC, {"p": RecordingSink()}, max_lead=10**9)
    assert lead_alias_session.lead == 10**9
    assert lead_alias_session.run().status is DeliveryStatus.COMPLETED


def test_session_is_iterable_and_report_indexing() -> None:
    sink = RecordingSink()
    session = DeliverySession(SMALL_DOC, {"only": sink}, lead=10**9)
    reports = list(session)
    assert len(reports) == 1
    assert reports[0].status is DeliveryStatus.COMPLETED
    assert session.report()["only"].accepted == 25
    with pytest.raises(KeyError):
        session.receipt("missing")
    with pytest.raises(KeyError):
        session.report().receipt("missing")
    with pytest.raises(IndexError):
        session.report()[5]


def test_run_max_pumps_raises_stalled() -> None:
    session = DeliverySession(SMALL_DOC, {"busy": CapacitySink(0)}, lead=3)
    with pytest.raises(DeliveryStalled):
        session.run(max_pumps=1)


def test_invalid_configuration_and_receiver_contract() -> None:
    sink = RecordingSink()
    with pytest.raises(ValueError):
        DeliverySession(SMALL_DOC, {"a": sink}, lead=-1)
    with pytest.raises(ValueError):
        DeliverySession(SMALL_DOC, {"a": sink}, lead="3")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        DeliverySession(SMALL_DOC, {"a": sink}, chunk_size=0)
    with pytest.raises(ValueError):
        DeliverySession(SMALL_DOC, {"a": sink}, chunk_size=1.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        DeliverySession(SMALL_DOC, {"a": sink}, max_pending_bytes=0)
    with pytest.raises(ValueError):
        DeliverySession(SMALL_DOC)
    with pytest.raises(rfc8785.CanonicalizationError):
        DeliverySession(SMALL_DOC, [object()])
    with pytest.raises(rfc8785.CanonicalizationError):
        DeliverySession(SMALL_DOC, {1: sink})
    with pytest.raises(rfc8785.CanonicalizationError):
        DeliverySession(SMALL_DOC, {"a": object()})
    with pytest.raises(rfc8785.CanonicalizationError):
        DeliverySession(SMALL_DOC, {"front": sink}, front=RecordingSink())

    with pytest.raises(ValueError):
        list(canonical_chunks(SMALL_DOC, chunk_size=0))
    with pytest.raises(ValueError):
        list(canonical_chunks(SMALL_DOC, chunk_size="x"))  # type: ignore[arg-type]


class BadCountSink:
    def write(self, data: bytes) -> int:
        return len(data) + 1


class BadTypeSink:
    def write(self, data: bytes) -> str:  # type: ignore[override]
        return "all"


def test_receiver_returning_impossible_count_raises() -> None:
    session = DeliverySession(SMALL_DOC, {"bad": BadCountSink()})
    with pytest.raises(rfc8785.CanonicalizationError, match="reported"):
        session.pump()


def test_receiver_returning_non_int_raises() -> None:
    session = DeliverySession(SMALL_DOC, {"bad": BadTypeSink()})
    with pytest.raises(rfc8785.CanonicalizationError, match="integer"):
        session.pump()


def test_sink_returning_none_is_treated_as_full_acceptance() -> None:
    class NoneSink:
        def __init__(self) -> None:
            self.buffer = bytearray()

        def write(self, data: bytes) -> None:
            self.buffer.extend(data)

    sink = NoneSink()
    report = deliver(SMALL_DOC, {"none": sink}, lead=16)
    assert report.status is DeliveryStatus.COMPLETED
    assert bytes(sink.buffer) == SMALL_BYTES


def test_serialization_failures_are_captured_per_document() -> None:
    for bad_tree, expected_error in [
        (float("nan"), rfc8785.FloatDomainError),
        (float("inf"), rfc8785.FloatDomainError),
        ("\udead", rfc8785.CanonicalizationError),
        ({1: 2}, rfc8785.CanonicalizationError),
        ({1, 2, 3}, rfc8785.CanonicalizationError),
    ]:
        sink = RecordingSink()
        session = DeliverySession(bad_tree, {"p": sink})
        report = session.run()
        assert report.status is DeliveryStatus.FAILED
        assert isinstance(report.error, expected_error)
        assert report.receipt("p").status is PathStatus.FAILED


def test_legacy_dump_and_dumps_remain_unchanged() -> None:
    assert rfc8785.dumps(SMALL_DOC) == SMALL_BYTES
    sink = BytesIO()
    rfc8785.dump(SMALL_DOC, sink)
    assert sink.getvalue() == SMALL_BYTES
    with pytest.raises(IntegerDomainError):
        rfc8785.dumps(2**53 + 1)
    with pytest.raises(rfc8785.FloatDomainError):
        rfc8785.dumps(float("nan"))


def test_receipt_dict_and_range_helpers() -> None:
    sink = CapacitySink(7)
    session = DeliverySession(SMALL_DOC, {"p": sink}, lead=10**9)
    session.pump()
    receipt = session.receipt("p")
    assert receipt.range.start == 0
    assert receipt.range.end == 7
    assert receipt.range.length == 7
    start, end = receipt.range
    assert (start, end) == (0, 7)
    assert receipt.received == 7
    assert receipt.bytes_received == 7
    data = receipt.to_dict()
    assert data["received_range"] == [0, 7]
    assert data["range"] == {"start": 0, "end": 7, "length": 7}
    assert json.dumps(data)


def test_session_accessors_and_receipt_snapshot() -> None:
    sink = RecordingSink()
    session = DeliverySession(
        SMALL_DOC,
        {"p": sink},
        lead=10**9,
        chunk_size=1234,
        max_pending_bytes=5678,
        document_id="doc-x",
    )
    assert session.lead == 10**9
    assert session.chunk_size == 1234
    assert session.max_pending_bytes == 5678
    assert session.document_id == "doc-x"
    assert session.produced == 0
    assert session.total is None
    assert session.pump_count == 0
    assert session.paused is False
    assert session.error is None
    assert session.path_names == ["p"]
    assert session.pending_bytes == 0

    session.pause()
    assert session.paused is True
    session.pump()
    assert session.pump_count == 0
    assert sink.accepted == 0

    session.resume()
    assert session.paused is False
    report = session.pump()
    assert session.pump_count == 1
    assert session.produced == 25
    assert session.total == 25
    assert session.pending_bytes == 0
    assert session.error is None
    assert report.status is DeliveryStatus.COMPLETED

    snapshots = session.receipts()
    assert set(snapshots) == {"p"}
    assert snapshots["p"].accepted == 25
    assert session.receipt("p").status is PathStatus.COMPLETED


def test_failure_session_exposes_error_property() -> None:
    session = DeliverySession(2**53 + 1, {"p": RecordingSink()})
    report = session.run()
    assert report.status is DeliveryStatus.FAILED
    assert isinstance(session.error, IntegerDomainError)
    assert session.total is None
    assert session.pump_count >= 1


def test_normalize_receiver_spec_internal_branches() -> None:
    first = RecordingSink()
    second = RecordingSink()
    third = RecordingSink()
    paths = delivery._normalize_receivers([None, {"front": first, "receiver-1": second}, third])
    assert paths["front"] is first
    assert paths["receiver-1"] is second
    assert paths["receiver-2"] is third

    fourth = RecordingSink()
    collision = delivery._normalize_receivers([{"front": first, "receiver-2": second}, fourth])
    assert collision["receiver-2-0"] is fourth

    with pytest.raises(rfc8785.CanonicalizationError, match="unsupported receiver"):
        delivery._normalize_receivers([12345])


class BrokenPipeSink:
    def __init__(self) -> None:
        self.accepted = 0

    def write(self, data: bytes) -> int:
        raise BrokenPipeError("device vanished")


def test_receiver_oserror_marks_path_exited_and_other_continues() -> None:
    broken = BrokenPipeSink()
    other = RecordingSink()
    session = DeliverySession(SMALL_DOC, {"broken": broken, "other": other}, lead=16)
    report = session.pump()
    assert report.receipt("broken").status is PathStatus.EXITED
    assert "BrokenPipeError" in (report.receipt("broken").exit_reason or "")
    final = session.run()
    assert final.receipt("other").status is PathStatus.COMPLETED
    assert other.accepted == 25


class AllMarkedSink(RecordingSink):
    rfc8785_exited = True


def test_all_paths_exited_report_is_exited() -> None:
    session = DeliverySession(SMALL_DOC, {"a": AllMarkedSink(), "b": AllMarkedSink()}, lead=16)
    report = session.pump()
    assert report.status is DeliveryStatus.EXITED
    assert all(receipt.status is PathStatus.EXITED for receipt in report.receipts.values())
    assert session.run().status is DeliveryStatus.EXITED


def test_pump_and_run_can_reraise_canonicalization_error_after_prefix() -> None:
    prefix_sink = RecordingSink()
    session = DeliverySession({"aaa": "x" * 12, "bad": 2**53 + 1}, {"p": prefix_sink}, lead=10**9)
    with pytest.raises(IntegerDomainError, match="9007199254740993"):
        session.pump(raise_on_error=True)
    assert session.report().status is DeliveryStatus.FAILED
    assert session.receipt("p").status is PathStatus.FAILED
    assert prefix_sink.accepted > 0

    run_session = DeliverySession({"bad": 2**53 + 1}, {"p": RecordingSink()})
    with pytest.raises(IntegerDomainError):
        run_session.run(raise_on_error=True)
    assert run_session.report().status is DeliveryStatus.FAILED

    with pytest.raises(IntegerDomainError):
        deliver({"bad": 2**53 + 1}, {"p": RecordingSink()}, raise_on_error=True)

    captured = deliver({"bad": 2**53 + 1}, {"p": RecordingSink()})
    assert captured.status is DeliveryStatus.FAILED
    assert isinstance(captured.error, IntegerDomainError)
