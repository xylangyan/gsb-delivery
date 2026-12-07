import dataclasses
import json

import pytest

import toolz
from toolz import interleave
from toolz.itertoolz import interleave as itertoolz_interleave
from toolz.recoverable import (
    Cargo,
    JsonCheckpointStore,
    MemoryCheckpointStore,
    RecoverableRoundReader,
    Redelivery,
    Record,
    SeqConflict,
    SkipEvidence,
    SupplementReceipt,
    recoverable_interleave,
    round_read,
)


class RecordingLog:
    """Source-log double that records every requested reopen position."""

    def __init__(self, source_id, records):
        self.source_id = source_id
        self.records = list(records)
        self.calls = []
        self._responses = []

    def add(self, record):
        self.records.append(record)
        return record

    def queue_response(self, records):
        self._responses.append(list(records))

    def reopen(self, after=None):
        call = {"after": after, "returned_seqs": []}
        self.calls.append(call)
        if self._responses:
            batch = self._responses.pop(0)
            call["returned_seqs"] = [record.seq for record in batch]
            return iter(batch)

        def replay():
            for record in self.records:
                if after is None or record.seq > after:
                    call["returned_seqs"].append(record.seq)
                    yield record

        return replay()


class RecordingSource:
    """Single-pass iterator double with counted reads plus a recording log."""

    def __init__(self, source_id, records=()):
        self.id = source_id
        self.log = RecordingLog(source_id, records)
        self.iter_calls = 0
        self.next_count = 0

    def add(self, record):
        self.log.add(record)
        return record

    def __iter__(self):
        self.iter_calls += 1
        records = self.log.records
        counter = self

        def single_pass():
            for record in records:
                counter.next_count += 1
                yield record

        return single_pass()


class FlakyStore:
    """Checkpoint store whose save fails once with an uncertain outcome."""

    def __init__(self, inner, fail_on_save):
        self.inner = inner
        self.fail_on_save = fail_on_save
        self.saves = 0

    def load(self):
        return self.inner.load()

    def save(self, checkpoint):
        self.saves += 1
        if self.saves == self.fail_on_save:
            raise RuntimeError("uncertain offline commit")
        self.inner.save(checkpoint)


def canonical_sources():
    a = RecordingSource("A", [
        Record.item("A", 1, "a1"),
        Record.item("A", 2, "a2"),
    ])
    b = RecordingSource("B", [
        Record.empty("B", 1),
        Record.item("B", 2, "b2"),
    ])
    c = RecordingSource("C", [
        Record.item("C", 1, "c1"),
        Record.end("C", 2),
    ])
    return [a, b, c]


def rounds_one_and_two(sources=None, store=None):
    sources = sources if sources is not None else canonical_sources()
    store = store if store is not None else MemoryCheckpointStore()
    first = RecoverableRoundReader.fresh(sources, store=store)
    first.run_round()
    reader = RecoverableRoundReader.recover(sources, store)
    second = reader.run_round()
    return reader, store, sources, first.checkpoint.reports[1], second


def all_cargo(reader):
    return [
        (cargo.source, cargo.seq, cargo.value)
        for report in reader.reports
        for cargo in report.items
    ]


def test_plain_interleave_entry_remains_unchanged():
    assert itertoolz_interleave is interleave
    assert list(interleave([[1, 2], [3, 4]])) == [1, 3, 2, 4]
    assert "".join(interleave(("ABC", "XY"))) == "AXBYC"
    assert "".join(interleave(("ABC", "1"))) == "A1BC"
    assert list(interleave([[1, 2], [1]])) == [1, 1, 2]
    assert callable(recoverable_interleave)
    assert callable(round_read)
    assert toolz.interleave is itertoolz_interleave


def test_basic_rounds_follow_registration_order_and_read_counts():
    sources = [
        RecordingSource("A", [
            Record.item("A", 1, "a1"),
            Record.item("A", 2, "a2"),
            Record.end("A", 3),
        ]),
        RecordingSource("B", [
            Record.empty("B", 1),
            Record.item("B", 2, "b2"),
            Record.end("B", 3),
        ]),
        RecordingSource("C", [
            Record.item("C", 1, "c1"),
            Record.end("C", 2),
        ]),
    ]
    reader = RecoverableRoundReader.fresh(sources)
    reports = reader.run()

    assert [report.round for report in reports] == [1, 2, 3]
    assert reports[0].values() == ["a1", "c1"]
    assert reports[0].pending == ("B",)
    assert reports[0].exited == ()
    assert reports[0].skips == (SkipEvidence("B", 1, 1),)
    assert reports[1].values() == ["a2", "b2"]
    assert reports[1].pending == ()
    assert reports[1].exited == ("C",)
    assert reports[1].exits[0].seq == 2
    assert reports[2].values() == []
    assert reports[2].exited == ("A", "B")

    assert [source.next_count for source in sources] == [3, 3, 2]
    assert [source.iter_calls for source in sources] == [1, 1, 1]
    assert all(source.log.calls == [] for source in sources)
    with pytest.raises(dataclasses.FrozenInstanceError):
        reports[0].round = 9

    functional = round_read(canonical_sources())
    first_report = next(iter(functional))
    assert first_report.values() == ["a1", "c1"]
    assert first_report.pending == ("B",)


def test_recovery_judges_a2_from_committed_reopen_positions():
    store = MemoryCheckpointStore()
    sources = canonical_sources()

    def crash_after_a_in_round_two(round_number, source_id, record):
        if round_number == 2 and source_id == "A":
            raise RuntimeError("simulated mid-round failure")

    first = RecoverableRoundReader.fresh(
        sources, store=store, on_visit=crash_after_a_in_round_two)
    round_one = first.run_round()
    assert round_one.values() == ["a1", "c1"]
    assert round_one.pending == ("B",)
    assert store.save_count == 1
    assert [source.next_count for source in sources] == [1, 1, 1]

    with pytest.raises(RuntimeError, match="simulated mid-round failure"):
        first.run_round()

    assert [source.next_count for source in sources] == [2, 1, 1]
    assert all(source.log.calls == [] for source in sources)
    assert sources[1].log.calls == []
    assert store.save_count == 1

    recovered = RecoverableRoundReader.recover(sources, store)
    assert recovered.mode == "log"
    assert [
        (source.id, call["after"])
        for source in sources
        for call in source.log.calls
    ] == [("A", 1), ("B", 1), ("C", 1)]

    round_two = recovered.run_round()
    assert round_two.round == 2
    assert round_two.values() == ["a2", "b2"]
    assert round_two.pending == ()
    assert round_two.exited == ("C",)
    assert all_cargo(recovered) == [
        ("A", 1, "a1"),
        ("C", 1, "c1"),
        ("A", 2, "a2"),
        ("B", 2, "b2"),
    ]
    assert recovered.reports[0] == round_one
    assert recovered.checkpoint.next_round == 3
    assert [source.iter_calls for source in sources] == [1, 1, 1]
    assert [len(source.log.calls) for source in sources] == [1, 1, 1]


def test_json_checkpoint_store_allows_real_process_restart(tmp_path):
    checkpoint_path = tmp_path / "round-checkpoint.json"
    store = JsonCheckpointStore(checkpoint_path)
    sources = canonical_sources()

    first = RecoverableRoundReader.fresh(sources, store=store)
    first.run_round()
    assert checkpoint_path.exists()

    restarted = RecoverableRoundReader.recover(
        sources, JsonCheckpointStore(checkpoint_path))
    round_two = restarted.run_round()
    assert round_two.values() == ["a2", "b2"]
    assert round_two.exited == ("C",)

    payload = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert payload["version"] == "toolz-recoverable-checkpoint/1"
    assert payload["next_round"] == 3
    assert set(payload["reports"]) == {"1", "2"}


def test_late_b1_is_a_separate_receipt_for_original_round():
    reader, _store, sources, round_one, round_two = rounds_one_and_two()
    b1 = Record.item("B", 3, "b1", origin_round=1, supplement=True)
    sources[1].add(b1)

    receipt = reader.ingest(b1)

    assert isinstance(receipt, SupplementReceipt)
    assert receipt.receipt_id == "supplement-r1-B-3"
    assert receipt.origin_round == 1
    assert receipt.issued_round == 3
    assert (receipt.source, receipt.seq, receipt.value) == ("B", 3, "b1")
    assert len(reader.receipts) == 1
    assert [report.round for report in reader.reports] == [1, 2]
    assert reader.reports[0] == round_one
    assert reader.reports[1] == round_two
    assert reader.reports[0].values() == ["a1", "c1"]
    assert reader.reports[0].pending == ("B",)
    assert reader.reports[1].values() == ["a2", "b2"]

    duplicate = reader.ingest(b1)
    assert isinstance(duplicate, Redelivery)
    assert len(reader.receipts) == 1
    assert len(reader.redeliveries) == 1


def test_duplicate_resends_and_equal_value_stays_distinct():
    reader, _store, sources, _round_one, _round_two = rounds_one_and_two()
    a_source = sources[0]

    a2_resend = Record.item("A", 2, "a2")
    b2_resend = Record.item("B", 2, "b2")
    for _ in range(3):
        assert isinstance(reader.ingest(a2_resend), Redelivery)
    for _ in range(2):
        assert isinstance(reader.ingest(b2_resend), Redelivery)
    assert len(reader.redeliveries) == 5

    equal_value_item = Record.item("A", 3, "a2")
    a_source.add(equal_value_item)
    reader.begin_round()
    effect = reader.visit("A")
    assert isinstance(effect, Cargo)
    assert (effect.source, effect.seq, effect.value) == ("A", 3, "a2")
    round_three = reader.finish_round()

    assert round_three.round == 3
    assert [(cargo.source, cargo.seq, cargo.value)
            for cargo in round_three.items] == [("A", 3, "a2")]
    assert all_cargo(reader) == [
        ("A", 1, "a1"),
        ("C", 1, "c1"),
        ("A", 2, "a2"),
        ("B", 2, "b2"),
        ("A", 3, "a2"),
    ]
    a_values = [(seq, value) for source, seq, value in all_cargo(reader)
                if source == "A"]
    assert a_values == [(1, "a1"), (2, "a2"), (3, "a2")]
    assert sum(value == "a2" for _seq, value in a_values) == 2
    assert a_source.log.calls[-1]["after"] == 2


def test_same_sequence_resends_pulled_by_round_are_counted_not_reemitted():
    source = RecordingSource("A", [
        Record.item("A", 1, "a1"),
        Record.item("A", 1, "a1"),
        Record.item("A", 1, "a1"),
        Record.end("A", 2),
    ])
    reader = RecoverableRoundReader.fresh([source])
    reports = reader.run()

    assert reader.reports[0].values() == ["a1"]
    assert [report.round for report in reports] == [1, 2, 3, 4]
    assert all(report.items == () for report in reports[1:3])
    assert reports[-1].exited == ("A",)
    assert [(notice.source, notice.seq) for notice in reader.redeliveries] == [
        ("A", 1), ("A", 1)]
    assert all_cargo(reader) == [("A", 1, "a1")]
    assert source.next_count == 4
    assert source.iter_calls == 1


def test_conflicting_reopen_suspends_only_that_source_and_others_finish():
    store = MemoryCheckpointStore()
    d_source = RecordingSource("D", [
        Record.item("D", 1, "notice-v1"),
        Record.empty("D", 2),
    ])
    sources = canonical_sources() + [d_source]

    first = RecoverableRoundReader.fresh(sources, store=store)
    round_one = first.run_round()
    assert round_one.values() == ["a1", "c1", "notice-v1"]
    assert round_one.pending == ("B",)

    reader = RecoverableRoundReader.recover(sources, store)
    round_two = reader.run_round()
    assert round_two.values() == ["a2", "b2"]
    assert round_two.pending == ("D",)
    assert round_two.exited == ("C",)

    sources[0].add(Record.end("A", 3))
    sources[1].add(Record.end("B", 3))
    d_source.log.queue_response([
        Record.item("D", 1, "notice-CHANGED"),
    ])

    round_three = reader.run_round()
    assert round_three.items == ()
    assert round_three.exited == ("A", "B")

    assert len(reader.conflicts) == 1
    conflict = reader.conflicts[0]
    assert isinstance(conflict, SeqConflict)
    assert (conflict.source, conflict.seq, conflict.round) == ("D", 1, 3)
    assert conflict.committed_value == "notice-v1"
    assert conflict.incoming_value == "notice-CHANGED"
    assert conflict.state == "suspended"
    assert reader.source_status("D") == "suspended"
    assert reader.source_status("A") == "ended"
    assert reader.source_status("B") == "ended"
    assert reader.source_status("C") == "ended"
    assert reader.run() == []

    assert [call["after"] for call in sources[2].log.calls] == [1]
    assert [call["after"] for call in d_source.log.calls] == [1, 2]
    assert d_source.log.calls[-1]["returned_seqs"] == [1]
    assert d_source.iter_calls == 1
    assert d_source.next_count == 1


def test_conflict_source_registered_first_does_not_block_others():
    store = MemoryCheckpointStore()
    d_source = RecordingSource("D", [
        Record.item("D", 1, "note-v1"),
    ])
    a_source = RecordingSource("A", [
        Record.item("A", 1, "a1"),
        Record.end("A", 2),
    ])
    sources = [d_source, a_source]

    first = RecoverableRoundReader.fresh(sources, store=store)
    round_one = first.run_round()
    assert round_one.values() == ["note-v1", "a1"]

    reader = RecoverableRoundReader.recover(sources, store)
    d_source.log.queue_response([
        Record.item("D", 1, "note-CHANGED"),
    ])
    round_two = reader.run_round()

    assert len(reader.conflicts) == 1
    assert reader.conflicts[0].source == "D"
    assert reader.source_status("D") == "suspended"
    assert round_two.exited == ("A",)
    assert reader.source_status("A") == "ended"
    assert reader.run() == []


def test_failed_uncertain_commit_does_not_forge_b_skip_evidence():
    inner = MemoryCheckpointStore()
    store = FlakyStore(inner, fail_on_save=2)
    sources = canonical_sources()

    reader = RecoverableRoundReader.fresh(sources, store=store)
    round_one = reader.run_round()
    assert round_one.pending == ("B",)
    assert inner.save_count == 1

    with pytest.raises(RuntimeError, match="uncertain offline commit"):
        reader.run_round()
    assert inner.save_count == 1

    recovered = RecoverableRoundReader.recover(sources, store)
    round_two = recovered.run_round()
    assert round_two.values() == ["a2", "b2"]
    assert round_two.skips == ()
    assert round_two.pending == ()
    assert round_two.exited == ("C",)

    b_skips = [
        (skip.seq, skip.round)
        for report in recovered.reports
        for skip in report.skips
        if skip.source == "B"
    ]
    assert b_skips == [(1, 1)]


def test_auto_entry_resumes_from_committed_checkpoint():
    store = MemoryCheckpointStore()
    sources = canonical_sources()

    first = recoverable_interleave(sources, store)
    assert first.mode == "live"
    assert first.run_round().round == 1

    resumed = recoverable_interleave(sources, store)
    assert resumed.mode == "log"
    round_two = resumed.run_round()
    assert round_two.values() == ["a2", "b2"]
    assert round_two.exited == ("C",)


def test_full_narrative_saga_recovery_late_resends_equal_value_conflict():
    store = MemoryCheckpointStore()
    sources = canonical_sources()
    d_source = RecordingSource("D", [
        Record.item("D", 1, "notice-v1"),
        Record.empty("D", 2),
    ])
    sources.append(d_source)
    a_source, b_source, c_source = sources[0], sources[1], sources[2]

    def crash_after_a_in_round_two(round_number, source_id, record):
        if round_number == 2 and source_id == "A":
            raise RuntimeError("crash after a2 landed")

    first = RecoverableRoundReader.fresh(
        sources, store=store, on_visit=crash_after_a_in_round_two)
    round_one = first.run_round()
    assert [cargo.value for cargo in round_one.items
            if cargo.source in ("A", "B", "C")] == ["a1", "c1"]
    assert round_one.pending == ("B",)
    assert [cargo.value for cargo in round_one.items
            if cargo.source == "D"] == ["notice-v1"]

    with pytest.raises(RuntimeError, match="crash after a2 landed"):
        first.run_round()
    assert [source.next_count for source in sources] == [2, 1, 1, 1]
    assert all(source.log.calls == [] for source in sources)

    reader = RecoverableRoundReader.recover(sources, store)
    assert [(source.id, call["after"])
            for source in sources for call in source.log.calls] == [
        ("A", 1), ("B", 1), ("C", 1), ("D", 1)]

    round_two = reader.run_round()
    assert [cargo.value for cargo in round_two.items] == ["a2", "b2"]
    assert round_two.exited == ("C",)
    assert round_two.pending == ("D",)

    b1 = Record.item("B", 3, "b1", origin_round=1, supplement=True)
    b_source.add(b1)
    for _ in range(3):
        reader.ingest(Record.item("A", 2, "a2"))
    for _ in range(2):
        reader.ingest(Record.item("B", 2, "b2"))
    assert len(reader.redeliveries) == 5

    a_source.add(Record.item("A", 3, "a2"))
    d_source.log.records.append(Record.empty("D", 3))

    round_three = reader.run_round()
    assert [(cargo.source, cargo.seq, cargo.value)
            for cargo in round_three.items] == [("A", 3, "a2")]
    assert round_three.pending == ("D",)
    assert len(reader.receipts) == 1
    receipt = reader.receipts[0]
    assert (receipt.origin_round, receipt.source, receipt.seq,
            receipt.value, receipt.issued_round) == (1, "B", 3, "b1", 3)

    a_source.add(Record.end("A", 4))
    b_source.add(Record.end("B", 4))
    d_source.log.queue_response([
        Record.item("D", 1, "notice-CHANGED"),
    ])
    round_four = reader.run_round()

    assert round_four.exited == ("A", "B")
    assert len(reader.conflicts) == 1
    conflict = reader.conflicts[0]
    conflict_fields = (
        conflict.source, conflict.seq,
        conflict.committed_value, conflict.incoming_value,
    )
    assert conflict_fields == ("D", 1, "notice-v1", "notice-CHANGED")
    assert reader.source_status("D") == "suspended"
    assert [reader.source_status(source.id) for source in sources[:3]] == [
        "ended", "ended", "ended"]
    assert reader.run() == []

    assert [call["after"] for call in c_source.log.calls] == [1]

    assert all_cargo(reader) == [
        ("A", 1, "a1"),
        ("C", 1, "c1"),
        ("D", 1, "notice-v1"),
        ("A", 2, "a2"),
        ("B", 2, "b2"),
        ("A", 3, "a2"),
    ]
    assert [report.round for report in reader.reports] == [1, 2, 3, 4]
    assert reader.reports[0].pending == ("B",)
    assert reader.reports[1].values() == ["a2", "b2"]
    assert [call["after"] for call in d_source.log.calls] == [1, 2, 3]
    assert d_source.log.calls[-1]["returned_seqs"] == [1]
    assert [source.iter_calls for source in sources] == [1, 1, 1, 1]
    assert [source.next_count for source in sources] == [2, 1, 1, 1]


def test_record_protocol_validation():
    with pytest.raises(ValueError):
        Record.item("A", 0, "a1")
    with pytest.raises(ValueError):
        Record(source="A", seq=1, kind="maybe")
    with pytest.raises(ValueError):
        Record.item("A", 1, None)
    with pytest.raises(ValueError):
        RecoverableRoundReader([
            RecordingSource("A"),
            RecordingSource("A"),
        ])
