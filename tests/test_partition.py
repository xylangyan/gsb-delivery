import numpy as np
from affine import Affine
from shapely.geometry import Polygon

from rasterstats.partition import (
    PartitionLedger,
    PartitionReport,
    partitioned_zonal_stats,
)

# The toy tiles from the requirement, kept in one place so the geometric
# expectations read like the prose: old is one row of four one-metre cells,
# new is a sheared two-by-three sheet.
OLD = np.array([[2.0, 4.0, 6.0, 8.0]])
NEW = np.array([[1.0, 2.0, 3.0], [10.0, np.nan, 20.0]])
OLD_AFFINE = Affine(1, 0, 0, 0, -1, 1)
NEW_AFFINE = Affine(1, -1, 2, 0, -1, 2)

FIELD_A = Polygon([(0, 0), (3, 0), (3, 1), (0, 1)])
FIELD_B = Polygon([(2, 0), (4, 0), (4, 1), (2, 1)])


def make_ledger(block_size=(1, 3)):
    ledger = PartitionLedger(block_size=block_size)
    ledger.register_tile("old", 1, array=OLD, affine=OLD_AFFINE, nodata=np.nan)
    ledger.register_tile("new", 1, array=NEW, affine=NEW_AFFINE, nodata=np.nan)
    ledger.register_field(
        "A",
        FIELD_A,
        new_tile="new",
        old_tile="old",
        new_window=((1, 2), (0, 3)),
        old_window=((0, 1), (0, 3)),
    )
    ledger.register_field(
        "B",
        FIELD_B,
        new_tile="new",
        old_tile="old",
        new_window=((1, 2), (1, 3)),
        old_window=((0, 1), (2, 4)),
    )
    return ledger


def by_id(report):
    return {item["field_id"]: item for item in report}


def test_source_and_read_windows_are_reported_per_field():
    ledger = make_ledger()
    report = by_id(ledger.report())

    assert report["A"]["new_source_window"] == ((1, 2), (0, 3))
    assert report["A"]["old_source_window"] == ((0, 1), (0, 3))
    assert report["B"]["new_source_window"] == ((1, 2), (1, 3))
    assert report["B"]["old_source_window"] == ((0, 1), (2, 4))

    # The physical read is allowed to be shared and block-aligned.
    assert report["A"]["new_read_window"] == report["B"]["new_read_window"]
    assert report["A"]["valid_area"] == 3.0
    assert report["A"]["mean"] == 26 / 3
    assert report["B"]["valid_area"] == 2.0
    assert report["B"]["mean"] == 13.5


def test_overlapping_fields_count_their_own_area():
    ledger = make_ledger()
    ledger.submit_ticket(
        sequence=1,
        ticket_id=1,
        tile_id="new",
        row=1,
        col=2,
        geometry=Polygon([(2, 0), (4, 0), (4, 1), (2, 1)]),
    )
    ledger.submit_ticket(
        sequence=2,
        ticket_id=2,
        tile_id="new",
        row=1,
        col=2,
        geometry=Polygon([(3, 0), (4, 0), (4, 1), (3, 1)]),
    )

    report = by_id(ledger.report())
    assert report["A"]["valid_area"] == 2.5
    assert report["A"]["mean"] == 6.4
    assert report["B"]["valid_area"] == 1.0
    assert report["B"]["mean"] == 7.0

    # Both tickets cover parts of B while both are active.  After ticket 1 is
    # revoked, only ticket 2 remains.
    assert report["A"]["blocked_by"] == [1]
    assert report["B"]["blocked_by"] == [1, 2]
    assert report["A"]["blocked_area"] == 0.5
    assert report["B"]["blocked_area"] == 1.0


def test_late_and_out_of_order_tickets_replay_by_sequence():
    ledger = make_ledger()
    # Ticket 2 and the revoke of ticket 1 arrive before ticket 1 itself.
    ledger.submit_ticket(
        sequence=2,
        ticket_id=2,
        tile_id="new",
        row=1,
        col=2,
        geometry=Polygon([(3, 0), (4, 0), (4, 1), (3, 1)]),
    )
    ledger.submit_ticket(sequence=3, ticket_id=3, revokes=1)
    ledger.submit_ticket(
        sequence=1,
        ticket_id=1,
        tile_id="new",
        row=1,
        col=2,
        geometry=Polygon([(2, 0), (4, 0), (4, 1), (2, 1)]),
    )
    # A duplicate of ticket 1 must not change the ledger.
    assert (
        ledger.submit_ticket(
            sequence=1,
            ticket_id=1,
            tile_id="new",
            row=1,
            col=2,
            geometry=Polygon([(2, 0), (4, 0), (4, 1), (2, 1)]),
        )
        is not None
    )

    report = by_id(ledger.report())
    assert report["A"]["valid_area"] == 3.0
    assert report["A"]["mean"] == 26 / 3
    assert report["B"]["valid_area"] == 1.5
    assert report["B"]["mean"] == 34 / 3
    # The remaining half square in B still belongs to ticket 2.
    assert report["B"]["blocked_by"] == [2]

    historical = by_id(ledger.report(sequence=2))
    assert historical["A"]["valid_area"] == 2.5
    assert historical["A"]["mean"] == 6.4
    assert historical["B"]["valid_area"] == 1.0
    assert historical["B"]["mean"] == 7.0


def test_historical_provenance_identifies_pixels_and_blockers():
    ledger = make_ledger()
    ledger.submit_ticket(
        sequence=1,
        ticket_id="T1",
        tile_id="new",
        row=1,
        col=2,
        geometry=Polygon([(2, 0), (4, 0), (4, 1), (2, 1)]),
    )
    ledger.submit_ticket(sequence=2, ticket_id="R1", revokes="T1")

    current = by_id(ledger.report())
    old = by_id(ledger.report(sequence=1))

    sources = {(p["source"], p["row"], p["col"]) for p in current["B"]["provenance"]}
    assert ("new", 1, 2) in sources
    assert old["B"]["blocked_by"] == ["T1"]
    assert current["B"]["blocked_by"] == []
    # Asking again does not re-read anything.
    assert ledger.report(sequence=1).read_count == 0


def test_repeated_delivery_does_no_body_reads():
    ledger = make_ledger()
    ledger.report()
    baseline_reads = ledger.read_count
    assert baseline_reads > 0

    ledger.submit_ticket(
        sequence=1,
        ticket_id=1,
        tile_id="new",
        row=1,
        col=2,
        geometry=Polygon([(2, 0), (4, 0), (4, 1), (2, 1)]),
    )
    first = ledger.report()
    assert first.read_count > 0
    reads_after_first = ledger.read_count

    # Re-sending the same record is a no-op and must not touch tile bodies.
    ledger.submit_ticket(
        sequence=1,
        ticket_id=1,
        tile_id="new",
        row=1,
        col=2,
        geometry=Polygon([(2, 0), (4, 0), (4, 1), (2, 1)]),
    )
    duplicate = ledger.report()
    assert duplicate.read_count == 0
    assert ledger.read_count == reads_after_first


def test_incremental_ticket_reads_stay_in_changed_blocks():
    # Two blocks across the new tile: columns 0-1 and column 2.  A ticket
    # touching only the value-20 cell must not re-read the column 0-1 block.
    ledger = PartitionLedger(block_size=(1, 2))
    ledger.register_tile("old", 1, array=OLD, affine=OLD_AFFINE, nodata=np.nan)
    ledger.register_tile("new", 1, array=NEW, affine=NEW_AFFINE, nodata=np.nan)
    ledger.register_field(
        "A",
        FIELD_A,
        new_tile="new",
        old_tile="old",
        new_window=((1, 2), (0, 3)),
        old_window=((0, 1), (0, 3)),
    )
    ledger.register_field(
        "B",
        FIELD_B,
        new_tile="new",
        old_tile="old",
        new_window=((1, 2), (1, 3)),
        old_window=((0, 1), (2, 4)),
    )
    ledger.report()

    ledger.submit_ticket(
        sequence=1,
        ticket_id=1,
        tile_id="new",
        row=1,
        col=2,
        geometry=Polygon([(2, 0), (4, 0), (4, 1), (2, 1)]),
    )
    revised = ledger.report()

    # The changed new cell is in new block (1, 1); the value-20 pixel spans
    # columns 2-4 in the sheared new tile.  No column 0-1 block may be read.
    seen_blocks = {(r["tile_id"], r["block"]) for r in revised.reads}
    assert ("new", (1, 0)) not in seen_blocks
    assert ("new", (1, 1)) in seen_blocks

    # Both overlapping fields must observe the newly blocked area.
    report = by_id(revised)
    assert report["A"]["valid_area"] == 2.5
    assert report["B"]["valid_area"] == 1.0


def test_dict_driven_entry_point():
    report = partitioned_zonal_stats(
        tiles={
            "old": {"array": OLD, "affine": OLD_AFFINE, "nodata": np.nan},
            "new": {"array": NEW, "affine": NEW_AFFINE, "nodata": np.nan},
        },
        fields={
            "A": {
                "geometry": FIELD_A,
                "new_tile": "new",
                "old_tile": "old",
                "new_window": ((1, 2), (0, 3)),
                "old_window": ((0, 1), (0, 3)),
            },
            "B": {
                "geometry": FIELD_B,
                "new_tile": "new",
                "old_tile": "old",
                "new_window": ((1, 2), (1, 3)),
                "old_window": ((0, 1), (2, 4)),
            },
        },
        tickets=[
            {
                "sequence": 1,
                "ticket_id": 1,
                "tile_id": "new",
                "row": 1,
                "col": 2,
                "geometry": ((2, 0), (4, 1)),
            }
        ],
    )
    assert isinstance(report, PartitionReport)
    data = by_id(report)
    assert data["A"]["valid_area"] == 2.5
    assert data["B"]["valid_area"] == 1.0


def test_tile_versions_are_registered_separately():
    ledger = PartitionLedger(block_size=(1, 4))
    ledger.register_tile("old", 1, array=OLD, affine=OLD_AFFINE, nodata=np.nan)
    replacement = np.array([[10.0, 20.0, 30.0, 40.0]])
    ledger.register_tile("old", 2, array=replacement, affine=OLD_AFFINE, nodata=np.nan)
    ledger.register_tile("new", 1, array=NEW, affine=NEW_AFFINE, nodata=np.nan)
    ledger.register_field(
        "A",
        FIELD_A,
        new_tile=("new", 1),
        old_tile=("old", 1),
        new_window=((1, 2), (0, 3)),
        old_window=((0, 1), (0, 3)),
    )
    assert ledger.report()[0]["valid_area"] == 3.0
    assert ledger.report()[0]["mean"] == 26 / 3
