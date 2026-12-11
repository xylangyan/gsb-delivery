import pytest

from stomp.archive import (
    ArchivedFrame,
    ArchiveStore,
    FRAME_ONLY,
    HeaderLine,
    HeaderRequirement,
    Licence,
    PROVENANCE_FAILURE,
    UnresolvableCorrection,
    VALUE_FAILURE,
    WHOLE_VOLUME,
    effective_lines,
    emit_corrected_archive,
    evaluate_frame,
    plan_errata,
    reopen_frame,
)

NOTE = b"x-note"


def make_archive():
    # S and T hold identical bytes; only the piece id distinguishes them.
    pieces = {
        "S": b"x-note:bay:1",
        "T": b"x-note:bay:1",
    }

    f1 = ArchivedFrame(
        "F1",
        b"SEND",
        [
            HeaderLine(NOTE, b"bay:1", "S", 0),
            HeaderLine(NOTE, b"bay:2", None, 1),
            HeaderLine(NOTE, b"done", None, 2),
            HeaderLine(b"destination", b"/q", None, 3),
        ],
        body=b"f1-body",
    )
    f2 = ArchivedFrame(
        "F2",
        b"MESSAGE",
        [
            HeaderLine(NOTE, b"bay:1", "S", 0),
            HeaderLine(NOTE, b"bay:1", "T", 1),
        ],
        body=b"f2-body",
    )

    requirements = {
        "F1": [
            HeaderRequirement(NOTE, 0, b"bay:2"),
            HeaderRequirement(NOTE, -1, b"done", expected_source=None),
        ],
        "F2": [
            HeaderRequirement(NOTE, 0, b"bay:1", expected_source="S"),
        ],
    }

    return pieces, [f1, f2], requirements


def make_licences():
    return [
        Licence("L1-retire-S", WHOLE_VOLUME, cost=1, piece="S"),
        Licence("L2-F1-drop-S", FRAME_ONLY, cost=2, piece="S", frame="F1"),
    ]


def reopen_bytes(reopened):
    raw = reopened.command + b"\n"
    for line in reopened.header_lines:
        raw += line.name + b":" + line.value + b"\n"
    raw += b"\n" + reopened.body + b"\x00"
    return raw


class TestErrataPlanning:
    def test_f1_alone_uses_cost_one_whole_volume_licence(self):
        _pieces, frames, requirements = make_archive()
        f1 = frames[0]
        ledger = plan_errata([f1], requirements, make_licences())

        assert ledger.cost == 1
        assert ledger.licence_ids == ("L1-retire-S",)

        lines = effective_lines(f1, ledger)
        assert [(line.value, line.source, line.position) for line in lines] == [
            (b"bay:2", None, 1),
            (b"done", None, 2),
            (b"/q", None, 3),
        ]
        first = [line for line in lines if line.name == NOTE][0]
        last = [line for line in lines if line.name == NOTE][-1]
        assert (first.value, first.source) == (b"bay:2", None)
        assert (last.value, last.source) == (b"done", None)

    def test_joint_issue_uses_cost_two_frame_only_licence(self):
        _pieces, frames, requirements = make_archive()
        ledger = plan_errata(frames, requirements, make_licences())

        assert ledger.cost == 2
        assert ledger.licence_ids == ("L2-F1-drop-S",)
        assert ledger.retired_pieces == frozenset()
        assert ledger.severed == frozenset({("F1", "S")})

        f1, f2 = frames
        f1_lines = effective_lines(f1, ledger)
        f1_notes = [line for line in f1_lines if line.name == NOTE]
        assert [line.value for line in f1_notes] == [b"bay:2", b"done"]
        assert f1_notes[0].source is None
        assert f1_notes[-1].source is None

        # F2 keeps every original line; its first x-note still comes from S.
        f2_lines = effective_lines(f2, ledger)
        assert [(line.value, line.source) for line in f2_lines] == [
            (b"bay:1", "S"),
            (b"bay:1", "T"),
        ]
        f2_first = [line for line in f2_lines if line.name == NOTE][0]
        assert f2_first.value == b"bay:1"
        assert f2_first.source == "S"

        assert evaluate_frame(f2, requirements["F2"], ledger) == []

    def test_tie_broken_by_licence_id(self):
        _pieces, frames, requirements = make_archive()
        f1 = frames[0]
        licences = [
            Licence("B-frame-only", FRAME_ONLY, cost=1, piece="S", frame="F1"),
            Licence("A-retire-S", WHOLE_VOLUME, cost=1, piece="S"),
        ]
        ledger = plan_errata([f1], requirements, licences)
        assert ledger.cost == 1
        assert ledger.licence_ids == ("A-retire-S",)

    def test_unresolvable_distinguishes_value_failure_from_provenance_failure(self):
        _pieces, frames, requirements = make_archive()
        # No frame-only licence available: the whole-volume one cannot fix
        # F1 without also stripping S from F2.
        licences = [Licence("L1-retire-S", WHOLE_VOLUME, cost=1, piece="S")]

        with pytest.raises(UnresolvableCorrection) as exc_info:
            plan_errata(frames, requirements, licences)

        err = exc_info.value

        # Baseline (no licence): F1 reads the wrong value.
        f1_failures = err.baseline["F1"]
        assert len(f1_failures) == 1
        assert f1_failures[0].reason == VALUE_FAILURE
        assert f1_failures[0].actual_value == b"bay:1"
        assert f1_failures[0].actual_source == "S"
        assert "F2" not in err.baseline

        # With S retired the value becomes right for F2 but its source is T.
        report = err.candidate_reports[frozenset(["L1-retire-S"])]
        f2_failures = report["F2"]
        assert len(f2_failures) == 1
        assert f2_failures[0].reason == PROVENANCE_FAILURE
        assert f2_failures[0].actual_value == b"bay:1"
        assert f2_failures[0].actual_source == "T"
        assert "F1" not in report

    def test_immutable_inline_line_is_unresolvable(self):
        frame = ArchivedFrame(
            "F",
            b"SEND",
            [HeaderLine(NOTE, b"wrong", None, 0)],
        )
        requirements = {"F": [HeaderRequirement(NOTE, 0, b"right")]}
        with pytest.raises(UnresolvableCorrection):
            plan_errata([frame], requirements, make_licences())


class TestReopenAndStorage:
    def test_reopen_preserves_bytes_positions_order_and_provenance(self):
        _pieces, frames, requirements = make_archive()
        ledger = plan_errata(frames, requirements, make_licences())
        f1, f2 = frames

        reopened_f1 = reopen_frame(f1, ledger)
        assert reopen_bytes(reopened_f1) == (
            b"SEND\nx-note:bay:2\nx-note:done\ndestination:/q\n\nf1-body\x00"
        )
        assert [line.position for line in reopened_f1.header_lines] == [1, 2, 3]

        reopened_f2 = reopen_frame(f2, ledger)
        assert reopen_bytes(reopened_f2) == (
            b"MESSAGE\nx-note:bay:1\nx-note:bay:1\n\nf2-body\x00"
        )
        assert [line.source for line in reopened_f2.header_lines] == ["S", "T"]

    def test_planning_reads_no_bytes_and_emission_reads_each_body_once(self):
        pieces, frames, requirements = make_archive()
        big_body = b"Z" * 10000
        f1, f2 = frames
        f2 = ArchivedFrame(
            f2.frame_id, f2.command, f2.header_lines, body=big_body
        )
        frames = [f1, f2]

        store = ArchiveStore(pieces, {"F1": b"f1-body", "F2": big_body})

        assert store.total_piece_reads() == 0
        assert store.total_body_reads() == 0

        ledger = plan_errata(frames, requirements, make_licences())

        # Candidate comparison never touched storage.
        assert store.total_piece_reads() == 0
        assert store.total_body_reads() == 0

        emitted = emit_corrected_archive(frames, ledger, store)

        assert store.body_reads == {"F1": 1, "F2": 1}
        # S survives (F2 still references it); T is read once; no piece is
        # fetched twice.
        assert store.piece_reads == {"S": 1, "T": 1}
        assert emitted[1].body == big_body

    def test_retired_piece_is_never_read_at_emission(self):
        pieces, frames, requirements = make_archive()
        f1 = frames[0]
        store = ArchiveStore(pieces, {"F1": b"f1-body"})

        ledger = plan_errata([f1], requirements, make_licences())
        assert ledger.licence_ids == ("L1-retire-S",)

        emitted = emit_corrected_archive([f1], ledger, store)
        assert store.total_piece_reads() == 0
        assert store.body_reads == {"F1": 1}
        assert reopen_bytes(emitted[0]) == (
            b"SEND\nx-note:bay:2\nx-note:done\ndestination:/q\n\nf1-body\x00"
        )

    def test_drifted_piece_bytes_are_detected(self):
        pieces, frames, requirements = make_archive()
        ledger = plan_errata(frames, requirements, make_licences())
        store = ArchiveStore(
            {"S": b"x-note:tampered", "T": b"x-note:bay:1"},
            {"F1": b"f1-body", "F2": b"f2-body"},
        )
        with pytest.raises(ValueError, match="S"):
            emit_corrected_archive(frames, ledger, store)
