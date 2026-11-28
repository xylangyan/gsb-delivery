"""Worked example matching the yearbook redistribution scenario.

Old regions ``A`` (11 people) and ``B`` (7 people) both flow into the
same two new-map targets ``X`` and ``Y``, but with different share
intervals. A county table suppresses one of B's cells to a range while
an upper-level aggregate still covers it. Independently rounding each
old region yields a tidy map whose X column carries exactly one person
too many; the integer solver instead recovers the unique legal
allocation matching every visible total.
"""

from __future__ import annotations

from fractions import Fraction

from pycountry.census.model import (
    Allocation,
    GeographicDefinition,
    Region,
    Table,
    Total,
    Vintage,
)

YEAR = 2018
EFFECTIVE_ON = "2018-06-01"
DEFS_V1 = "defs-2018-v1"
ALLOCS_V1 = "allocs-2018-v1"
BOUNDARY_V2 = "new-base-v2"
BOUNDARY_V3 = "new-base-v3"


def build_vintage() -> Vintage:
    regions = (
        Region(code="A", name="Old Hundred A", total=11, parent_code="G"),
        Region(code="B", name="Old Hundred B", total=7, parent_code="G"),
    )
    allocations = (
        # A: 11 people, both destination intervals span two integers.
        Allocation("A", "X", (Fraction(1, 3), Fraction(1, 2))),
        Allocation("A", "Y", (Fraction(1, 2), Fraction(2, 3))),
        # B: same two destinations, deliberately different proportions.
        Allocation("B", "X", (Fraction(1, 4), Fraction(3, 7))),
        Allocation("B", "Y", (Fraction(4, 7), Fraction(3, 4))),
    )
    county_table = Table(
        table_id="county-2018",
        boundary_version=BOUNDARY_V2,
        totals=(
            # B -> X is suppressed: no per-cell value, only an allowed range.
            Total.cell("B", "X", (1, 3), note="suppressed small cell"),
        ),
    )
    upper_table = Table(
        table_id="upper-2018",
        boundary_version=BOUNDARY_V2,
        totals=(
            # The upper aggregate still includes the suppressed B -> X cell.
            Total.parent("G", 18, note="A + B, all destinations"),
            Total.target("X", 6, note="new base map column total"),
            Total.target("Y", 12, note="new base map column total"),
        ),
    )
    return Vintage(
        year=YEAR,
        effective_on=EFFECTIVE_ON,
        definitions_version=DEFS_V1,
        allocations_version=ALLOCS_V1,
        regions=regions,
        allocations=allocations,
        tables=(county_table, upper_table),
        merge_groups={},
    )


def build_vintage_with_conflicting_table() -> Vintage:
    """Same vintage plus a newly arrived, contradictory upper total.

    The new release claims target X totals 9 people on boundary v3,
    while the established table on boundary v2 requires X = 6. The
    contradiction report cites both original totals and their boundary
    versions so they can be re-checked at source immediately.
    """
    base = build_vintage()
    conflicting = Table(
        table_id="upper-2018-addendum",
        boundary_version=BOUNDARY_V3,
        totals=(
            Total.target("X", 9, note="newly supplied upper-level total"),
        ),
    )
    return Vintage(
        year=base.year,
        effective_on=base.effective_on,
        definitions_version=DEFS_V1,
        allocations_version=ALLOCS_V1,
        regions=base.regions,
        allocations=base.allocations,
        tables=(*base.tables, conflicting),
    )


def code_reuse_definitions() -> tuple[GeographicDefinition, ...]:
    """Code ``X`` denoted two different geographies over time."""
    return (
        GeographicDefinition(
            code="X",
            name="Oldshire Hundred (historical extent)",
            valid_from="2010-01-01",
            valid_to="2020-01-01",
            kind="hundred",
            version=DEFS_V1,
        ),
        GeographicDefinition(
            code="X",
            name="Newshire District (reorganised extent)",
            valid_from="2020-01-01",
            valid_to=None,
            kind="district",
            version="defs-2020-v1",
        ),
    )


EXPECTED_SOLUTION = {
    ("A", "X"): 4,
    ("A", "Y"): 7,
    ("B", "X"): 2,
    ("B", "Y"): 5,
}
"""The unique integer allocation satisfying every visible total."""
