from __future__ import annotations

import asyncio
import json

import pytest

from graphql.inspection import (
    MAX_SEGMENT_BYTES,
    InspectionListService,
    ItemAddedReceipt,
    NoteEvent,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def describe_inspection_list_service():
    def orders_pending_items_by_priority_then_insertion():
        service = InspectionListService()
        service.add_item("Y")
        service.add_item("X")
        assert service.order == ("Y", "X")
        service.set_pending("X", False)
        assert service.order == ("Y", "X")
        service.add_item("Z", priority=5)
        assert service.order == ("Z", "Y", "X")
        assert service.pending == ("Z", "Y")

    async def publishes_the_three_revisions_of_the_scenario():
        service = InspectionListService()
        service.add_item("X")
        service.add_item("Y")
        revision1 = service.publish()
        assert revision1.order == ("X", "Y")
        assert revision1.pending == ("X", "Y")

        service.set_pending("X", False)
        revision2 = service.publish()
        assert revision2.order == ("Y", "X")
        assert revision2.pending == ("Y",)

        service.add_item("Z", priority=10)
        revision3 = service.publish()
        assert revision3.order == ("Z", "Y", "X")
        assert revision3.pending == ("Z", "Y")
        assert [revision.version for revision in service.revisions] == [1, 2, 3]

    async def keeps_segment_numbers_local_to_each_revision():
        service = InspectionListService()
        service.add_item("X")
        service.add_item("Y")
        revision1 = service.publish()
        service.set_pending("X", False)
        revision2 = service.publish()
        service.add_item("Z", priority=10)
        revision3 = service.publish()
        for revision in revision1, revision2, revision3:
            assert revision.segments[0].number == 0
        assert revision1.segments[0].body != revision2.segments[0].body
        assert revision2.segments[0].body != revision3.segments[0].body

    async def resolves_positions_against_the_addressed_revision():
        service = InspectionListService()
        service.add_item("X")
        service.add_item("Y")
        service.publish()
        service.set_pending("X", False)
        service.publish()
        service.add_item("Z", priority=10)
        service.publish()
        assert service.resolve_position(1, 0) == "X"
        assert service.resolve_position(1, 1) == "Y"
        assert service.resolve_position(3, 0) == "Z"
        assert service.resolve_position(3, 1) == "Y"
        assert service.resolve_position(3, 2) == "X"
        assert service.resolve_position(1, 2) is None

    async def adopts_a_late_note_for_the_position_of_its_own_revision():
        service = InspectionListService()
        service.add_item("X")
        service.add_item("Y")
        service.publish()
        service.set_pending("X", False)
        service.publish()
        service.add_item("Z", priority=10)
        service.publish()
        result = service.replay(
            [NoteEvent("late-1", revision=1, position=0, note="old")]
        )
        assert result.notes == {"X": "old"}
        assert result.audit[0].item_id == "X"
        assert result.applied[0].item_id == "X"

    async def ignores_a_redelivered_note_of_the_same_event():
        service = InspectionListService()
        service.add_item("X")
        service.publish()
        first = service.replay(
            [
                NoteEvent("late-1", revision=1, position=0, note="old"),
                NoteEvent("late-1", revision=1, position=0, note="old"),
            ]
        )
        assert first.notes == {"X": "old"}
        assert [entry.duplicate for entry in first.audit] == [False, True]
        assert len(first.applied) == 1

    async def replays_a_reconnect_response_without_moving_items():
        service = InspectionListService()
        service.add_item("X")
        service.add_item("Y")
        service.publish()
        service.set_pending("X", False)
        service.publish()
        service.add_item("Z", priority=10)
        revision3 = service.publish()

        result = service.replay(
            notes=[
                NoteEvent("late-1", revision=1, position=0, note="original"),
                NoteEvent("late-1", revision=1, position=0, note="original"),
                NoteEvent(
                    "fix-1",
                    revision=3,
                    position=2,
                    note="corrected",
                    correction=True,
                ),
            ],
            receipts=[
                ItemAddedReceipt("receipt-z", revision=3, item_id="Z", priority=10),
            ],
        )

        assert result.order == ("Z", "Y", "X")
        assert result.pending == ("Z", "Y")
        assert result.notes == {"X": "corrected"}
        assert result.version == revision3.version
        assert [note.item_id for note in result.corrections] == ["X"]
        assert len(result.corrections) == 1
        assert result.receipts[0].added is False
        added = [receipt.item_id for receipt in result.receipts if receipt.added]
        assert added == []

    async def ignores_a_late_original_after_the_current_correction():
        service = InspectionListService()
        service.add_item("X")
        service.add_item("Y")
        service.publish()
        service.set_pending("X", False)
        service.publish()
        service.add_item("Z", priority=10)
        service.publish()
        result = service.replay(
            notes=[
                NoteEvent(
                    "fix-1", revision=3, position=2, note="fixed", correction=True
                ),
                NoteEvent("late-1", revision=1, position=0, note="original"),
            ]
        )
        assert result.notes == {"X": "fixed"}
        assert [note.note for note in result.applied] == ["fixed"]

    async def keeps_the_note_of_y_when_replaying_the_scenario():
        service = InspectionListService()
        service.add_item("X")
        service.add_item("Y")
        service.publish()
        service.apply_note(NoteEvent("y-note", revision=1, position=1, note="plain"))
        service.set_pending("X", False)
        service.publish()
        service.add_item("Z", priority=10)
        service.publish()
        result = service.replay(
            notes=[
                NoteEvent("late-1", revision=1, position=0, note="original"),
                NoteEvent(
                    "fix-1", revision=3, position=2, note="fixed", correction=True
                ),
            ]
        )
        assert result.notes == {"X": "fixed", "Y": "plain"}
        assert [note.item_id for note in result.corrections] == ["X"]
        assert len(result.corrections) == 1

    async def replays_the_exact_reconnect_response_of_the_scenario():
        service = InspectionListService()
        service.add_item("X")
        service.add_item("Y")
        service.publish()
        service.set_pending("X", False)
        service.publish()
        service.add_item("Z", priority=10)
        service.publish()
        service.apply_note(NoteEvent("y-1", revision=2, position=0, note="kept"))
        service.publish()
        response = [
            NoteEvent("late-1", revision=1, position=0, note="original"),
            NoteEvent("late-1", revision=1, position=0, note="original"),
            NoteEvent("late-2", revision=1, position=0, note="other original"),
            NoteEvent(
                "fix-1", revision=3, position=2, note="corrected", correction=True
            ),
        ]
        receipts = [ItemAddedReceipt("added-z", revision=3, item_id="Z", priority=10)]
        result = service.replay(notes=response, receipts=receipts)

        assert result.order == ("Z", "Y", "X")
        assert result.pending == ("Z", "Y")
        assert result.notes == {"X": "corrected", "Y": "kept"}
        assert len(result.corrections) == 1
        assert result.corrections[0].item_id == "X"
        assert result.receipts[0].added is False
        audited = [
            (entry.event_id, entry.item_id, entry.duplicate) for entry in result.audit
        ]
        assert audited == [
            ("late-1", "X", False),
            ("late-1", "X", True),
            ("late-2", "X", False),
            ("fix-1", "X", False),
        ]
        assert service.order == ("Z", "Y", "X")
        assert service.current.order == ("Z", "Y", "X")
        assert service.inspect_response(3).order == ("Z", "Y", "X")

    async def adds_a_received_item_only_once():
        service = InspectionListService()
        service.publish()
        receipt = ItemAddedReceipt("receipt-z", revision=1, item_id="Z", priority=7)
        result = service.replay(receipts=[receipt])
        assert result.receipts[0].added is True
        assert result.order == ("Z",)
        repeated = service.replay(receipts=[receipt])
        assert repeated.receipts[0].added is False
        assert repeated.order == ("Z",)

    async def can_reopen_the_current_list_and_trace_items_to_a_revision():
        service = InspectionListService()
        service.add_item("X")
        service.add_item("Y")
        service.publish()
        service.set_pending("X", False)
        service.publish()
        service.add_item("Z", priority=10)
        service.publish()
        current = service.open_list()
        assert current["version"] == 3
        assert current["order"] == ["Z", "Y", "X"]
        assert [item["id"] for item in current["items"]] == ["Z", "Y", "X"]
        for item in current["items"]:
            position = item["position"]
            assert service.resolve_position(current["version"], position) == item["id"]
        rebuilt = service.inspect_response(current["version"])
        assert rebuilt.order == tuple(current["order"])
        assert rebuilt.pending == tuple(current["pending"])
        assert [entry.formatted for entry in rebuilt.entries] == current["items"]

    async def can_inspect_all_three_published_revisions():
        service = InspectionListService()
        service.add_item("X")
        service.add_item("Y")
        service.publish()
        service.set_pending("X", False)
        service.publish()
        service.add_item("Z", priority=10)
        service.publish()
        revisions = service.revisions
        assert [revision.order for revision in revisions] == [
            ("X", "Y"),
            ("Y", "X"),
            ("Z", "Y", "X"),
        ]
        assert [revision.pending for revision in revisions] == [
            ("X", "Y"),
            ("Y",),
            ("Z", "Y"),
        ]
        for revision in revisions:
            assert revision.responses == tuple(
                dict(segment.body) for segment in revision.segments
            )
            view = service.view(revision.version)
            assert view.version == revision.version
            assert view.order == revision.order
            assert view.pending == revision.pending
            inspected = service.inspect_response(revision.version)
            assert inspected.order == revision.order
            assert inspected.pending == revision.pending
            assert [entry.item_id for entry in inspected.entries] == list(
                revision.order
            )

    async def keeps_a_single_note_correction_below_the_size_limit():
        service = InspectionListService()
        for index in range(10_000):
            service.add_item(f"item-{index:05d}", priority=index % 7)
        service.publish()
        service.apply_note(NoteEvent("note-0", revision=1, position=0, note="initial"))
        service.publish()
        service.apply_note(
            NoteEvent(
                "fix-0",
                revision=1,
                position=0,
                note="short fix",
                correction=True,
            )
        )
        revision = service.publish()
        assert service.revision_bytes(revision) <= MAX_SEGMENT_BYTES
        response = json.dumps(
            [segment.formatted for segment in revision.segments],
            separators=(",", ":"),
        )
        assert note_only_response(response)
        assert len(response.encode()) <= MAX_SEGMENT_BYTES
        assert service.order == tuple(
            f"item-{index:05d}"
            for index in sorted(range(10_000), key=lambda index: (-(index % 7), index))
        )

    async def publishes_the_changed_note_only_in_a_small_response():
        service = InspectionListService()
        service.add_item("X")
        service.add_item("Y")
        service.publish()
        service.apply_note(NoteEvent("note-0", revision=1, position=0, note="initial"))
        service.publish()
        service.apply_note(
            NoteEvent("fix-0", revision=1, position=0, note="fix", correction=True)
        )
        revision = service.publish()
        assert service.revision_bytes(revision) <= 128
        assert revision.segments[0].formatted["notes"] == {"X": "fix"}
        assert "order" not in revision.segments[0].formatted

    async def does_not_move_items_when_a_note_or_an_old_segment_is_replayed():
        service = InspectionListService()
        service.add_item("X")
        service.add_item("Y")
        service.publish()
        service.set_pending("X", False)
        service.publish()
        service.add_item("Z", priority=10)
        service.publish()
        order_before = service.order
        service.replay(
            notes=[
                NoteEvent("note-0", revision=1, position=0, note="old"),
                NoteEvent("note-0", revision=1, position=0, note="old"),
                NoteEvent("fix-0", revision=3, position=2, note="fix", correction=True),
            ],
            receipts=[ItemAddedReceipt("receipt-z", revision=3, item_id="Z")],
        )
        assert service.order == order_before
        assert service.current.order == ("Z", "Y", "X")

    async def keeps_an_independent_subscription_receiving_its_results():
        service = InspectionListService()
        service.add_item("X")
        subscription = service.subscribe()
        service.publish()
        received = await subscription.__anext__()

        async def work():
            service.apply_note(NoteEvent("note-0", revision=1, position=0, note="old"))
            service.replay(
                notes=[
                    NoteEvent("note-0", revision=1, position=0, note="old"),
                    NoteEvent("late", revision=1, position=0, note="late"),
                ]
            )
            service.set_pending("X", False)
            return service.publish()

        revision = await asyncio.create_task(work())
        message = await subscription.__anext__()
        await subscription.aclose()
        assert received["version"] == 1
        assert message["version"] == revision.version
        assert message["order"] == ["X"]
        assert message["pending"] == []


def note_only_response(response: str) -> bool:
    body = json.loads(response)
    return any("notes" in segment for segment in body)
