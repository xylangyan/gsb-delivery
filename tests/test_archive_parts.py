from __future__ import annotations

import pytest

from python_multipart import (
    IndexedReceiver,
    IndexedRequest,
    JointIssuanceError,
    LegacyReceiver,
    LegacyRequest,
    Pairing,
    Part,
    UnknownPickError,
    build_message,
    plan_for_receiver,
    plan_joint_issue,
    split_parts,
)
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import Field, File, FormParser

BOUNDARY = b"archive-boundary"
UNSET = object()


def _part(name: str, filename: object = UNSET, body: bytes = b"", extra_headers: tuple[str, ...] = ()) -> bytes:
    disposition = f'Content-Disposition: form-data; name="{name}"'
    if filename is not UNSET:
        assert isinstance(filename, bytes)
        disposition += f'; filename="{filename.decode()}"'
    lines = [disposition, *extra_headers]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def _message(chunks: list[bytes], boundary: bytes = BOUNDARY) -> bytes:
    framed = [b"--" + boundary + b"\r\n" + chunk for chunk in chunks]
    return b"\r\n".join(framed) + b"\r\n--" + boundary + b"--\r\n"


@pytest.fixture
def original_parts() -> tuple[bytes, list[Part]]:
    # Original order: A(1) B(2) M(3) C(4) N(5) D(6); C and D share one body.
    message = _message(
        [
            _part("proof", filename=b"", body=b""),
            _part("proof", body=b"bodyB"),
            _part("meta", body=b"M"),
            _part("proof", filename=b"p.txt", body=b"same-body", extra_headers=("Content-Type: text/plain",)),
            _part("meta", body=b"N"),
            _part("proof", filename=b"q.txt", body=b"same-body"),
        ]
    )
    return message, split_parts(message, BOUNDARY)


@pytest.fixture
def parts(original_parts: tuple[bytes, list[Part]]) -> list[Part]:
    return original_parts[1]


@pytest.fixture
def requests() -> tuple[list[LegacyRequest], list[IndexedRequest]]:
    legacy = [
        LegacyRequest(name=b"proof", kind="file", position="first", allowed=frozenset({4, 6})),
        LegacyRequest(name=b"meta", kind="field", position="last", allowed=frozenset({3, 5})),
    ]
    indexed = [
        IndexedRequest(name=b"proof", ordinal=1, allowed=frozenset({2})),
        IndexedRequest(name=b"meta", ordinal=1, allowed=frozenset({3, 5})),
    ]
    return legacy, indexed


def test_split_classifies_parts_and_preserves_original_bytes(original_parts: tuple[bytes, list[Part]]) -> None:
    message, parts = original_parts
    assert [part.occurrence for part in parts] == [1, 2, 3, 4, 5, 6]

    a, b, m, c, n, d = parts
    assert (a.name, a.kind, a.filename, a.body, a.is_actual_file) == (b"proof", "file", b"", b"", False)
    assert (b.name, b.kind, b.filename, b.is_actual_file) == (b"proof", "field", None, False)
    assert (m.name, m.kind, m.filename, m.body) == (b"meta", "field", None, b"M")
    assert (c.name, c.kind, c.filename, c.body, c.is_actual_file) == (b"proof", "file", b"p.txt", b"same-body", True)
    assert (n.name, n.body) == (b"meta", b"N")
    assert (d.name, d.kind, d.filename, d.is_actual_file) == (b"proof", "file", b"q.txt", True)

    # C and D are different occurrences even though their bodies are identical.
    assert c.body == d.body and c is not d and c.occurrence != d.occurrence

    # Header and body slices must be exact, in-place bytes of the original message.
    for part in parts:
        needle = part.header_block + b"\r\n\r\n" + part.body
        assert message.find(needle) == part.frame_start + len(BOUNDARY) + 4
        assert message[part.frame_start : part.frame_end].startswith(b"--" + BOUNDARY)


def test_rebuilt_table_roundtrips_through_real_form_parser(parts: list[Part]) -> None:
    new_boundary = b"rewritten-frame"
    table = build_message([parts[1], parts[5]], new_boundary)
    assert table.startswith(b"--" + new_boundary + b"\r\n")
    assert table.endswith(b"--" + new_boundary + b"--\r\n")
    assert b"archive-boundary" not in table

    seen: list[tuple[str, bytes | None, bytes | None]] = []

    def on_field(field: Field) -> None:
        seen.append(("field", field.field_name, field.value))

    def on_file(file: File) -> None:
        file.file_object.seek(0)
        seen.append(("file", file.field_name, file.file_object.read()))
        file.close()

    parser = FormParser("multipart/form-data", on_field, on_file, boundary=new_boundary)
    parser.write(table)
    parser.finalize()
    assert seen == [("field", b"proof", b"bodyB"), ("file", b"proof", b"same-body")]


def test_empty_filename_fires_real_on_file_and_keeps_ordinal(parts: list[Part]) -> None:
    empty_named = parts[0]
    legacy = LegacyReceiver([empty_named], BOUNDARY)

    assert len(legacy.events) == 1
    event = legacy.events[0]
    assert (event.kind, event.name, event.filename, event.body) == ("file", b"proof", b"", b"")
    # An empty body must not turn the part into an ordinary field.
    assert legacy.pick(b"proof", "field", "first") is None
    # It is not an actual-file candidate for legacy first/last file selection.
    assert legacy.pick(b"proof", "file", "first") is None

    indexed = IndexedReceiver([empty_named, parts[1]], BOUNDARY)
    first = indexed.pick(b"proof", 1)
    second = indexed.pick(b"proof", 2)
    assert first is not None and (first.kind, first.filename, first.body) == ("file", b"", b"")
    assert second is not None and second.kind == "field"


def test_legacy_skips_empty_filename_when_picking_first_actual_file(parts: list[Part]) -> None:
    # A(1, filename=""), C(4, p.txt), D(6, q.txt): the first actual file is C.
    legacy = LegacyReceiver([parts[0], parts[3], parts[5]], BOUNDARY)
    picked = legacy.pick(b"proof", "file", "first")
    last = legacy.pick(b"proof", "file", "last")
    assert picked is not None and picked.source.occurrence == 4
    assert last is not None and last.source.occurrence == 6


def test_proof_only_minimal_table_is_b_and_c(
    parts: list[Part], requests: tuple[list[LegacyRequest], list[IndexedRequest]]
) -> None:
    legacy, indexed = requests
    plan = plan_joint_issue(parts, [legacy[0]], [indexed[0]], frozenset(), [])
    assert [part.occurrence for part in plan.kept] == [2, 4]


def test_joint_issue_with_manifest_keeps_b_n_d(
    parts: list[Part], requests: tuple[list[LegacyRequest], list[IndexedRequest]]
) -> None:
    legacy, indexed = requests
    manifest = [
        Pairing(main=4, attachments=frozenset({3}), receivers=frozenset(("legacy", "indexed"))),
        Pairing(main=6, attachments=frozenset({5}), receivers=frozenset(("legacy", "indexed"))),
    ]
    plan = plan_joint_issue(parts, legacy, indexed, frozenset({5}), manifest)
    assert [part.occurrence for part in plan.kept] == [2, 5, 6]

    legacy_receiver = LegacyReceiver(plan.kept, BOUNDARY)
    indexed_receiver = IndexedReceiver(plan.kept, BOUNDARY)

    # Callback kinds follow the original order of the retained parts.
    assert legacy_receiver.callback_kinds == [("field", b"proof"), ("field", b"meta"), ("file", b"proof")]
    assert indexed_receiver.callback_kinds == legacy_receiver.callback_kinds

    legacy_proof = legacy_receiver.pick(b"proof", "file", "first")
    legacy_meta = legacy_receiver.pick(b"meta", "field", "last")
    indexed_proof = indexed_receiver.pick(b"proof", 1)
    indexed_meta = indexed_receiver.pick(b"meta", 1)
    assert legacy_proof is not None and legacy_proof.source.occurrence == 6
    assert legacy_meta is not None and legacy_meta.source.occurrence == 5
    assert indexed_proof is not None and indexed_proof.source.occurrence == 2
    assert indexed_meta is not None and indexed_meta.source.occurrence == 5

    # Both receivers read exactly the attachment approved for the selected main D(6).
    legacy_metas = {event.source.occurrence for event in legacy_receiver.events_for(b"meta")}
    indexed_metas = {event.source.occurrence for event in indexed_receiver.events_for(b"meta")}
    assert legacy_metas == indexed_metas == {5}


def test_split_manifest_forbids_joint_issue_but_allows_separate_ones(
    parts: list[Part], requests: tuple[list[LegacyRequest], list[IndexedRequest]]
) -> None:
    legacy, indexed = requests
    split_manifest = [
        Pairing(main=4, attachments=frozenset({3}), receivers=frozenset(("indexed",))),
        Pairing(main=6, attachments=frozenset({5}), receivers=frozenset(("legacy",))),
    ]

    with pytest.raises(JointIssuanceError):
        plan_joint_issue(parts, legacy, indexed, frozenset(), split_manifest)

    legacy_plan = plan_for_receiver("legacy", parts, legacy, indexed, frozenset(), split_manifest)
    indexed_plan = plan_for_receiver("indexed", parts, legacy, indexed, frozenset(), split_manifest)
    assert [part.occurrence for part in legacy_plan.kept] == [5, 6]
    assert [part.occurrence for part in indexed_plan.kept] == [2, 3, 4]

    legacy_receiver = LegacyReceiver(legacy_plan.kept, BOUNDARY)
    indexed_receiver = IndexedReceiver(indexed_plan.kept, BOUNDARY)
    legacy_proof = legacy_receiver.pick(b"proof", "file", "first")
    legacy_meta = legacy_receiver.pick(b"meta", "field", "last")
    indexed_proof = indexed_receiver.pick(b"proof", 1)
    indexed_meta = indexed_receiver.pick(b"meta", 1)
    assert legacy_proof is not None and legacy_proof.source.occurrence == 6
    assert legacy_meta is not None and legacy_meta.source.occurrence == 5
    assert indexed_proof is not None and indexed_proof.source.occurrence == 2
    assert indexed_meta is not None and indexed_meta.source.occurrence == 3


def test_minimalness_then_occurrence_order_tiebreak() -> None:
    message = _message([_part("x", body=value) for value in (b"1", b"2", b"3", b"4")])
    small = split_parts(message, BOUNDARY)

    first_plan = plan_for_receiver(
        "legacy",
        small,
        [LegacyRequest(name=b"x", kind="field", position="first", allowed=frozenset({1, 2, 3, 4}))],
        [],
        frozenset(),
        [],
    )
    assert [part.occurrence for part in first_plan.kept] == [1]

    last_plan = plan_for_receiver(
        "legacy",
        small,
        [LegacyRequest(name=b"x", kind="field", position="last", allowed=frozenset({2, 3}))],
        [],
        frozenset({1}),
        [],
    )
    assert [part.occurrence for part in last_plan.kept] == [1, 2]

    indexed_plan = plan_for_receiver(
        "indexed", small, [], [IndexedRequest(name=b"x", ordinal=2, allowed=frozenset({3, 4}))], frozenset(), []
    )
    assert [part.occurrence for part in indexed_plan.kept] == [1, 3]


def test_chunked_feeding_matches_whole_table(parts: list[Part]) -> None:
    table_bytes = build_message([parts[1], parts[4], parts[5]], BOUNDARY)
    chunked: list[tuple[str, bytes | None]] = []

    def on_field(field: Field) -> None:
        chunked.append(("field", field.field_name))

    def on_file(file: File) -> None:
        chunked.append(("file", file.field_name))
        file.close()

    parser = FormParser("multipart/form-data", on_field, on_file, boundary=BOUNDARY)
    for offset in range(0, len(table_bytes), 7):
        parser.write(table_bytes[offset : offset + 7])
    parser.finalize()

    receiver = LegacyReceiver([parts[1], parts[4], parts[5]], BOUNDARY)
    assert chunked == receiver.callback_kinds


def test_dropped_parts_leave_no_trace(parts: list[Part]) -> None:
    kept = [parts[1], parts[4], parts[5]]
    table_bytes = build_message(kept, BOUNDARY)
    re_split = split_parts(table_bytes, BOUNDARY)

    assert [part.name for part in re_split] == [part.name for part in kept]
    assert [part.body for part in re_split] == [part.body for part in kept]
    for original, replayed in zip(kept, re_split, strict=True):
        assert replayed.header_block == original.header_block
        assert replayed.body == original.body
        assert replayed.filename == original.filename


def test_deliveries_trace_back_to_original_byte_locations(
    original_parts: tuple[bytes, list[Part]], requests: tuple[list[LegacyRequest], list[IndexedRequest]]
) -> None:
    message, parts = original_parts
    legacy, indexed = requests
    manifest = [
        Pairing(main=4, attachments=frozenset({3}), receivers=frozenset(("legacy", "indexed"))),
        Pairing(main=6, attachments=frozenset({5}), receivers=frozenset(("legacy", "indexed"))),
    ]
    plan = plan_joint_issue(parts, legacy, indexed, frozenset({5}), manifest)
    table_bytes = build_message(plan.kept, BOUNDARY)

    # Retained header/body bytes appear verbatim in the issued table; only frames differ.
    for kept_part in plan.kept:
        assert kept_part.header_block in table_bytes
        assert kept_part.body in table_bytes
        assert message[kept_part.frame_start : kept_part.frame_end].startswith(b"--" + BOUNDARY)

    legacy_receiver = LegacyReceiver(plan.kept, BOUNDARY)
    indexed_receiver = IndexedReceiver(plan.kept, BOUNDARY)

    for event in [*legacy_receiver.events, *indexed_receiver.events]:
        source = event.source
        # The delivered bytes are exactly the original part's bytes at its location.
        assert event.body == source.body
        original_span = source.header_block + b"\r\n\r\n" + source.body
        assert message.find(original_span, source.frame_start) == source.frame_start + len(BOUNDARY) + 4
        assert 1 <= source.occurrence <= len(parts)
        assert parts[source.occurrence - 1] is source


def test_validation_rejects_unknown_references(parts: list[Part]) -> None:
    with pytest.raises(UnknownPickError):
        plan_joint_issue(
            parts, [], [], frozenset(), [Pairing(main=99, attachments=frozenset(), receivers=frozenset(("legacy",)))]
        )
    with pytest.raises(UnknownPickError):
        plan_joint_issue(
            parts,
            [LegacyRequest(name=b"proof", kind="file", position="first", allowed=frozenset({3}))],
            [],
            frozenset(),
            [],
        )
    with pytest.raises(UnknownPickError):
        plan_for_receiver(
            "legacy",
            parts,
            [LegacyRequest(name=b"proof", kind="file", position="first", allowed=frozenset({9}))],
            [],
            frozenset(),
            [],
        )
    with pytest.raises(UnknownPickError):
        plan_for_receiver(
            "indexed", parts, [], [IndexedRequest(name=b"proof", ordinal=1, allowed=frozenset({3}))], frozenset(), []
        )
    with pytest.raises(UnknownPickError):
        plan_for_receiver("legacy", parts, [], [], frozenset({99}), [])
    with pytest.raises(ValueError, match="ordinal"):
        plan_for_receiver(
            "indexed", parts, [], [IndexedRequest(name=b"proof", ordinal=0, allowed=frozenset({2}))], frozenset(), []
        )


def test_split_rejects_malformed_messages() -> None:
    with pytest.raises(MultipartParseError):
        split_parts(b"not a multipart body", BOUNDARY)
    with pytest.raises(MultipartParseError):
        split_parts(b"--" + BOUNDARY + b"--\r\n", BOUNDARY)


def test_split_tolerates_spacing_variants_in_disposition() -> None:
    message = _message(
        [b'Content-Disposition:  form-data ; name="proof"; filename="a.txt"\r\nContent-Type: text/plain\r\n\r\npayload']
    )
    parsed = split_parts(message, BOUNDARY)
    assert len(parsed) == 1
    assert (parsed[0].name, parsed[0].kind, parsed[0].filename, parsed[0].body) == (
        b"proof",
        "file",
        b"a.txt",
        b"payload",
    )

    # The verbatim header still parses after the frame is rewritten.
    receiver = LegacyReceiver(parsed, b"other-boundary")
    assert receiver.callback_kinds == [("file", b"proof")]
    picked = receiver.pick(b"proof", "file", "first")
    assert picked is not None and picked.body == b"payload"
