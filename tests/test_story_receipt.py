# -*- coding: utf-8 -*-
"""
Executable specification for GSB1109-PERSONAL-62402.

The story describes a weighing-machine receiver whose records have the form

    编号:«"物料"»<LF>

with an outer guillemet quote layer and an inner ASCII-quote layer.  These
tests pin the exact fixtures from the narrative:

* both trial rolls really keep the shared prefix ``甲:«"米`` while their
  complete materials are ``米箱`` (甲卷) and ``米袋`` (乙卷);
* a truly sealed roll stops at the unclosed inner quote -> sealed_unclosed;
* a roll whose shards have not all arrived -> waiting, and a late chunk of
  the same roll completes it; a different-number item is another source;
* the old line where ``»`` appears while the inner ``"`` is still open is
  illegal_label;
* every marker keeps character positions and UTF-8 byte intervals;
* branches/recorders are isolated, withdrawal only touches its own branch,
  and old branches can reopen their receipts;
* resident buffers grow only with active branches and unfinished bodies.
"""

import json
import os
import subprocess
import sys

import pytest

from ply.receipt import (
    ACTIVE,
    COMPLETE,
    ILLEGAL_LABEL,
    SEALED_UNCLOSED,
    WAITING,
    WITHDRAWN,
    Branch,
    ReceiptReceiver,
    Roll,
    Span,
    story_scenario,
    parse_record,
    parse_record_text,
    PREFIX_SHARED,
    RECORD_JIA_XIANG,
    RECORD_YI_DAI,
    SEALED_UNCLOSED_TEXT,
    SHARD_PREFIX,
    SHARD_TAIL,
    ILLEGAL_OLD_LINE,
    OTHER_NUMBER_ITEM,
)

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")


def byte_off(text, char_pos):
    return len(text[:char_pos].encode("utf-8"))


# ---------------------------------------------------------------------------
# Exact fixture shapes and position intervals
# ---------------------------------------------------------------------------

def test_fixture_constants_match_story():
    assert RECORD_JIA_XIANG == '甲:«"米箱"»\n'
    assert RECORD_YI_DAI == '甲:«"米袋"»\n'
    assert PREFIX_SHARED == '甲:«"米'
    assert SEALED_UNCLOSED_TEXT == '甲:«"米'
    assert SHARD_PREFIX == '甲:«"米'
    assert ILLEGAL_OLD_LINE == '甲:«"米»\n'
    # « and » are U+00AB/U+00BB -> two UTF-8 bytes; Han characters -> three.
    assert len(RECORD_JIA_XIANG) == 9
    assert len(RECORD_JIA_XIANG.encode("utf-8")) == 17


def test_good_record_material_and_dual_positions():
    record = parse_record(RECORD_JIA_XIANG)

    assert record.record_id == "甲"
    assert record.material == "米箱"
    assert record.raw == RECORD_JIA_XIANG
    assert record.terminated is True

    # Whole-record interval: all 9 characters / 17 UTF-8 bytes.
    assert record.span == Span(0, 9, 0, 17)
    assert record.span.char_length == 9
    assert record.span.byte_length == 17

    # Material 米箱 occupies characters [4, 6) and bytes [7, 13).
    assert record.material_span == Span(4, 6, 7, 13)
    assert record.material_span.slice_chars(RECORD_JIA_XIANG) == "米箱"

    expected_kinds = ["id", "separator", "outer_open", "inner_open",
                      "material", "inner_close", "outer_close", "newline"]
    assert [marker.kind for marker in record.markers] == expected_kinds

    for marker in record.markers:
        s = marker.span
        assert s.byte_start == byte_off(RECORD_JIA_XIANG, s.char_start)
        assert s.byte_end == byte_off(RECORD_JIA_XIANG, s.char_end)
        assert s.byte_length == len(
            RECORD_JIA_XIANG[s.char_start:s.char_end].encode("utf-8")
        )

    outer_close = record.marker("outer_close")
    assert outer_close.span == Span(7, 8, 14, 16)
    assert outer_close.text == "»"
    newline = record.marker("newline")
    assert newline.span == Span(8, 9, 16, 17)


def test_yi_dai_has_same_prefix_positions_but_different_material_span():
    record = parse_record(RECORD_YI_DAI)
    assert record.material == "米袋"
    assert record.material_span == Span(4, 6, 7, 13)
    assert record.raw == RECORD_YI_DAI


# ---------------------------------------------------------------------------
# The two trial rolls sharing the prefix must not contaminate each other
# ---------------------------------------------------------------------------

def test_two_trial_rolls_shared_prefix_keep_their_own_material():
    receiver = ReceiptReceiver()
    receiver.open_branch("记录人甲", "甲支", roll_id="甲卷")
    receiver.open_branch("记录人甲", "乙支", roll_id="乙卷")

    outcome_jia = receiver.submit("记录人甲", "甲支", RECORD_JIA_XIANG, roll_id="甲卷")
    receiver.seal("记录人甲", "甲支", roll_id="甲卷")

    # 乙卷 arrives as the shared prefix first, then its own completing tail.
    wait = receiver.submit("记录人甲", "乙支", PREFIX_SHARED, roll_id="乙卷")
    assert wait.kind == WAITING
    assert wait.pending_bytes == len(PREFIX_SHARED.encode("utf-8")) == 10
    assert wait.quote_depth == 2

    outcome_yi = receiver.submit("记录人甲", "乙支", '袋"»\n', roll_id="乙卷")
    receiver.seal("记录人甲", "乙支", roll_id="乙卷")

    assert outcome_jia.records[0].material == "米箱"
    assert outcome_yi.records[0].material == "米袋"

    jia = receiver.accepted("记录人甲", "甲支")[0]
    yi = receiver.accepted("记录人甲", "乙支")[0]
    assert (jia.record_id, jia.material, jia.roll_id) == ("甲", "米箱", "甲卷")
    assert (yi.record_id, yi.material, yi.roll_id) == ("甲", "米袋", "乙卷")

    # Independent quote state: every finished roll is back at depth zero and
    # carries no resident tail.
    for progress in receiver.progress("记录人甲"):
        assert progress.quote_depth == 0
        assert progress.pending_bytes == 0
        assert progress.status == COMPLETE


# ---------------------------------------------------------------------------
# Sealed roll stopping at the unclosed inner quote
# ---------------------------------------------------------------------------

def test_sealed_roll_unclosed_inner_quote():
    roll = Roll(roll_id="真封卷", recorder="记录人甲", branch="封卷支")
    feeding = roll.feed(SEALED_UNCLOSED_TEXT)
    assert feeding.kind == WAITING
    assert roll.status == WAITING

    outcome = roll.seal()

    assert outcome.kind == SEALED_UNCLOSED
    assert outcome.status == SEALED_UNCLOSED
    assert roll.status == SEALED_UNCLOSED
    assert roll.records == []
    assert len(roll.errors) == 1

    error = roll.errors[0]
    assert error.code == SEALED_UNCLOSED
    assert error.reason == "sealed_with_unclosed_quote"
    assert error.open_layer == "inner"
    assert error.fragment == SEALED_UNCLOSED_TEXT
    # The unclosed inner quote opens at character 3 / byte 6; the terminal
    # interval covers the opening quote and the surviving fragment 米.
    assert error.span == Span(3, 5, 6, 10)
    assert error.span.slice_chars(SEALED_UNCLOSED_TEXT) == '"米'


# ---------------------------------------------------------------------------
# Incomplete shards -> waiting; late same-roll chunk; other number is another
# source
# ---------------------------------------------------------------------------

def test_shard_waiting_then_late_chunk_and_other_source():
    receiver = ReceiptReceiver()
    receiver.open_branch("记录人甲", "分卷支", roll_id="未齐分卷")
    receiver.open_branch("记录人甲", "他源支", roll_id="他号来件")

    first = receiver.submit("记录人甲", "分卷支", SHARD_PREFIX, roll_id="未齐分卷")
    assert first.kind == WAITING
    assert receiver.progress("记录人甲", "分卷支")[0].status == WAITING
    assert receiver.accepted("记录人甲", "分卷支") == []

    # An incoming item with a different 编号 from a different source arrives.
    other = receiver.submit("记录人甲", "他源支", OTHER_NUMBER_ITEM,
                            roll_id="他号来件")
    receiver.seal("记录人甲", "他源支", roll_id="他号来件")
    assert other.records[0].record_id == "丙"
    assert other.records[0].material == "豆油"

    # The waiting roll is still untouched by the other source.
    assert receiver.accepted("记录人甲", "分卷支") == []
    assert receiver.progress("记录人甲", "分卷支")[0].pending_chars == 5

    # The late chunk is the continuation of the SAME roll.
    late = receiver.submit("记录人甲", "分卷支", SHARD_TAIL, roll_id="未齐分卷")
    receiver.seal("记录人甲", "分卷支", roll_id="未齐分卷")

    assert late.kind == "accepted"
    record = receiver.accepted("记录人甲", "分卷支")[0]
    assert record.record_id == "甲"
    assert record.material == "米箱"
    assert record.material_span == Span(4, 6, 7, 13)
    assert record.raw == RECORD_JIA_XIANG

    # The two sources remain distinct formal records.
    all_records = receiver.accepted("记录人甲")
    assert [(r.roll_id, r.record_id, r.material) for r in all_records] == [
        ("未齐分卷", "甲", "米箱"),
        ("他号来件", "丙", "豆油"),
    ]


# ---------------------------------------------------------------------------
# Illegal old line: outer quote appears while inner quote is open
# ---------------------------------------------------------------------------

def test_illegal_old_line_outer_before_inner_close():
    roll = Roll(roll_id="旧行", recorder="记录人甲", branch="旧行支")
    outcome = roll.feed(ILLEGAL_OLD_LINE)

    assert outcome.kind == ILLEGAL_LABEL
    assert outcome.status == ACTIVE  # recovered and resynchronized at newline
    assert len(outcome.errors) == 1
    error = outcome.errors[0]
    assert error.code == ILLEGAL_LABEL
    assert error.reason == "outer_quote_before_inner_close"
    assert error.open_layer == "inner"
    # The offending » is at character 5 / byte 10 (« is 2 UTF-8 bytes).
    assert error.span == Span(5, 6, 10, 12)
    assert error.span.slice_chars(ILLEGAL_OLD_LINE) == "»"
    assert roll.records == []

    # The branch keeps working after the error and the error stays queryable.
    following = roll.feed(RECORD_JIA_XIANG)
    assert following.kind == "accepted"
    assert following.records[0].material == "米箱"
    roll.seal()
    assert len(roll.errors) == 1
    assert len(roll.records) == 1


def test_illegal_quote_detected_across_chunk_boundary_with_absolute_span():
    roll = Roll(roll_id="旧行", recorder="r", branch="b")
    roll.feed('甲:«"米')
    outcome = roll.feed('»\n')
    error = outcome.errors[0]
    assert error.code == ILLEGAL_LABEL
    assert error.span == Span(5, 6, 10, 12)


# ---------------------------------------------------------------------------
# Recorder switch must not misroute error slips
# ---------------------------------------------------------------------------

def test_recorder_switch_keeps_error_routing_original_owner():
    receiver = ReceiptReceiver()
    receiver.open_branch("原记录人", "支一", roll_id="r1")
    receiver.open_branch("新记录人", "支二", roll_id="r2")

    receiver.submit("原记录人", "支一", ILLEGAL_OLD_LINE, roll_id="r1")
    receiver.submit("新记录人", "支二", ILLEGAL_OLD_LINE, roll_id="r2")

    old_errors = receiver.errors("原记录人", "支一")
    new_errors = receiver.errors("新记录人", "支二")
    assert len(old_errors) == 1
    assert len(new_errors) == 1
    assert old_errors[0].recorder == "原记录人"
    assert old_errors[0].branch == "支一"
    assert new_errors[0].recorder == "新记录人"
    assert new_errors[0].branch == "支二"

    assert [e.recorder for e in receiver.errors()] == ["原记录人", "新记录人"]
    assert receiver.errors("新记录人") == new_errors
    assert receiver.errors("原记录人") == old_errors

    old_snapshot = receiver.reopen("原记录人", "支一")
    assert [e.code for e in old_snapshot.errors] == [ILLEGAL_LABEL]


# ---------------------------------------------------------------------------
# Branch isolation under interleaved nested exits (the "missing one layer" bug)
# ---------------------------------------------------------------------------

def test_interleaved_branches_keep_their_own_quote_layers():
    branch_a = Roll(roll_id="A", recorder="r", branch="a")
    branch_b = Roll(roll_id="B", recorder="r", branch="b")

    # A's trial exits the INNER layer only: it has closed " but not yet ».
    partial_a = '甲:«"米箱"'
    outcome_a = branch_a.feed(partial_a)
    assert outcome_a.kind == WAITING
    assert branch_a.quote_depth == 1
    assert branch_a.stack == ["outer"]

    # B's next normal exit must still balance all of its own layers.
    outcome_b = branch_b.feed(RECORD_YI_DAI)
    assert outcome_b.kind == "accepted"
    assert outcome_b.records[0].material == "米袋"
    assert branch_b.quote_depth == 0
    assert branch_b.stack == []

    # A's state was not stolen or popped by B.
    assert branch_a.quote_depth == 1
    tail_a = branch_a.feed('»\n')
    assert tail_a.records[0].material == "米箱"
    assert branch_a.quote_depth == 0
    branch_a.seal()
    branch_b.seal()


def test_branch_objects_do_not_share_scanner_state():
    lane_a = Branch("r", "a")
    lane_b = Branch("r", "b")
    assert lane_a.rolls[lane_a.default_roll_id] is not lane_b.rolls[lane_b.default_roll_id]
    roll_a = lane_a.roll()
    roll_b = lane_b.roll()
    assert roll_a is not roll_b
    roll_a.feed(PREFIX_SHARED)
    assert roll_a.pending_chars == 5
    assert roll_a.buffer == PREFIX_SHARED
    assert roll_b.pending_chars == 0
    roll_b.feed(RECORD_JIA_XIANG)
    assert roll_b.records[0].material == "米箱"
    assert roll_a.records == []


# ---------------------------------------------------------------------------
# Withdrawal isolates state changes and old branches stay reopenable
# ---------------------------------------------------------------------------

def test_withdraw_only_changes_own_branch_and_reopens_receipts():
    receiver = ReceiptReceiver()
    receiver.open_branch("记录人甲", "活支", roll_id="live")
    receiver.open_branch("记录人甲", "撤支", roll_id="gone")
    receiver.submit("记录人甲", "活支", RECORD_JIA_XIANG, roll_id="live")
    receiver.submit("记录人甲", "撤支", RECORD_YI_DAI, roll_id="gone")

    snapshot = receiver.withdraw("记录人甲", "撤支")
    assert snapshot.status == WITHDRAWN
    assert snapshot.withdrawn is True
    assert len(snapshot.records) == 1
    assert snapshot.records[0].material == "米袋"
    assert snapshot.pending_bytes == 0

    # Further input to a withdrawn branch is a withdrawn result, no mutation.
    blocked = receiver.submit("记录人甲", "撤支", RECORD_JIA_XIANG, roll_id="gone")
    assert blocked.kind == WITHDRAWN
    assert len(receiver.accepted("记录人甲", "撤支")) == 1

    # The other branch is completely unaffected.
    live = receiver.submit("记录人甲", "活支", RECORD_YI_DAI, roll_id="live")
    receiver.seal("记录人甲", "活支", roll_id="live")
    assert live.records[0].material == "米袋"
    assert len(receiver.accepted("记录人甲", "活支")) == 2

    # Tracing the old branch reopens its existing receipts.
    reopened = receiver.reopen("记录人甲", "撤支")
    assert reopened.status == WITHDRAWN
    assert [r.material for r in reopened.records] == ["米袋"]
    assert reopened.rolls[0].status == WITHDRAWN


# ---------------------------------------------------------------------------
# The full narrative scenario, counts and JSON report
# ---------------------------------------------------------------------------

def test_story_scenario_end_to_end():
    receiver = story_scenario()

    records = receiver.accepted()
    errors = receiver.errors()

    # Cross-branch query follows branch registration order; each branch's own
    # ledger is chronological.  The 分卷 roll is registered before the 他源
    # roll even though its completing chunk arrives later.
    assert [(r.branch, r.roll_id, r.material) for r in records] == [
        ("支一", "甲试收", "米箱"),
        ("支二", "乙试收", "米袋"),
        ("分卷支", "未齐分卷", "米箱"),
        ("他源支", "他号来件", "豆油"),
    ]

    codes = {}
    for error in errors:
        codes[(error.recorder, error.branch, error.roll_id)] = error.code
    assert codes[("记录人乙", "支三", "乙错误试收")] == ILLEGAL_LABEL
    assert codes[("记录人甲", "封卷支", "真封卷")] == SEALED_UNCLOSED
    assert codes[("记录人甲", "旧行支", "旧行")] == ILLEGAL_LABEL
    assert len(errors) == 3

    # The sealed-unclosed receipt carries the exact narrative interval.
    sealed_error = next(e for e in errors if e.code == SEALED_UNCLOSED)
    assert sealed_error.span == Span(3, 5, 6, 10)

    # Report is JSON serializable with Chinese text intact.
    report = receiver.report()
    encoded = json.dumps(report, ensure_ascii=False)
    assert "米箱" in encoded and "米袋" in encoded
    again = json.loads(encoded)
    assert again["accepted_count"] == 4
    assert again["error_count"] == 3
    assert again["resident_bytes"] == 0


def test_query_filters_by_original_recorder_and_branch():
    receiver = story_scenario()
    assert len(receiver.accepted("记录人甲")) == 4
    assert len(receiver.accepted("记录人乙")) == 0  # 乙's branch only errored
    assert len(receiver.errors("记录人乙")) == 1
    assert len(receiver.errors("记录人甲", "旧行支")) == 1
    assert len(receiver.errors("记录人甲", "封卷支")) == 1
    progress = receiver.progress("记录人甲", "封卷支")
    assert progress[0].status == SEALED_UNCLOSED


def test_formal_records_only_from_complete_rolls():
    receiver = ReceiptReceiver()
    receiver.open_branch("r", "open", roll_id="open-roll")
    receiver.open_branch("r", "done", roll_id="done-roll")

    # A fully formed line on a still-open shard stream is parsed but is not
    # yet a formal record of a complete volume.
    receiver.submit("r", "open", RECORD_JIA_XIANG, roll_id="open-roll")
    assert len(receiver.accepted("r", "open")) == 1
    assert receiver.formal_records("r", "open") == []

    # Sealing the roll promotes its records to the formal ledger.
    receiver.seal("r", "open", roll_id="open-roll")
    assert [r.material for r in receiver.formal_records("r", "open")] == ["米箱"]

    receiver.submit("r", "done", RECORD_YI_DAI, roll_id="done-roll")
    receiver.seal("r", "done", roll_id="done-roll")
    formal = receiver.formal_records("r")
    assert {r.material for r in formal} == {"米袋", "米箱"}


# ---------------------------------------------------------------------------
# Scale / residency invariants
# ---------------------------------------------------------------------------

def test_residency_follows_only_active_branches_and_unfinished_body():
    receiver = ReceiptReceiver()
    receiver.open_branch("r", "big", roll_id="big")

    base = RECORD_JIA_XIANG * 10          # confirmed body at ten samples
    big_body = base * 10                  # ... grown tenfold again
    outcome = receiver.submit("r", "big", big_body, roll_id="big")
    receiver.seal("r", "big", roll_id="big")

    assert len(receiver.accepted("r", "big")) == 100
    assert all(record.material == "米箱" for record in receiver.accepted("r", "big"))
    roll = receiver.branch("r", "big").roll("big")
    assert roll.buffer == ""
    assert roll.pending_bytes == 0
    assert receiver.resident_bytes() == 0

    # An active branch with a genuinely unfinished tail retains exactly that
    # tail (and nothing else from the confirmed body).
    receiver.open_branch("r", "tail", roll_id="tail")
    tail = '甲:«"' + "米" * 1000
    receiver.submit("r", "tail", tail, roll_id="tail")
    tail_roll = receiver.branch("r", "tail").roll("tail")
    assert tail_roll.pending_chars == len(tail)
    assert tail_roll.pending_bytes == len(tail.encode("utf-8"))
    assert receiver.resident_bytes() == tail_roll.pending_bytes

    # Withdrawing releases the resident buffer but keeps all receipts.
    receiver.withdraw("r", "tail")
    assert receiver.resident_bytes() == 0
    assert len(receiver.reopen("r", "tail").records) == 0
    assert len(receiver.reopen("r", "big").records) == 100


def test_many_small_chunks_do_not_accumulate_buffers():
    roll = Roll(roll_id="chunked", recorder="r", branch="c")
    text = RECORD_YI_DAI
    last_outcome = None
    for char in text:
        last_outcome = roll.feed(char)
    roll.seal()
    assert last_outcome.records[0].material == "米袋"
    assert last_outcome.records[0].material_span == Span(4, 6, 7, 13)
    assert roll.records[0].material == "米袋"
    assert roll.buffer == ""


# ---------------------------------------------------------------------------
# UTF-8 byte chunks split in the middle of a multi-byte character
# ---------------------------------------------------------------------------

def test_byte_chunks_split_inside_utf8_character():
    roll = Roll(roll_id="bytes", recorder="r", branch="b")
    data = RECORD_JIA_XIANG.encode("utf-8")
    split = 4  # inside the 3-byte encoding of 甲 (bytes 0..2) / ':' at 3
    roll.feed(data[:split])
    roll.feed(data[split:])
    roll.seal()
    record = roll.records[0]
    assert record.material == "米箱"
    assert record.span == Span(0, 9, 0, 17)
    assert record.material_span == Span(4, 6, 7, 13)


# ---------------------------------------------------------------------------
# Module alias surface and helper entry points
# ---------------------------------------------------------------------------

def test_alias_modules_reexport_same_engine():
    import receipt as top_receipt
    import receiver as top_receiver
    import weighing as top_weighing

    assert top_receipt.ReceiptReceiver is ReceiptReceiver
    assert top_receiver.Receiver is ReceiptReceiver
    assert top_weighing.WeighingReceiver is ReceiptReceiver
    assert top_receipt.Roll is Roll


def test_parse_record_text_reports_waiting_then_sealed_unclosed():
    merged = parse_record_text(SEALED_UNCLOSED_TEXT)
    assert merged["kind"] == SEALED_UNCLOSED
    assert merged["errors"][0]["code"] == SEALED_UNCLOSED

    illegal = parse_record_text(ILLEGAL_OLD_LINE)
    assert illegal["kind"] == ILLEGAL_LABEL
    assert illegal["errors"][0]["span"]["char_start"] == 5


def test_cli_demo_reports_scenario(tmp_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "ply.receipt", "--demo"],
        cwd=os.path.dirname(SRC),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["accepted_count"] == 4
    assert report["error_count"] == 3


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
