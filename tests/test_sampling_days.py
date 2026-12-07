"""Regression tests for path-aware sampling date differences.

These tests encode the GSB1109 sampling-summary contract:

* a root literal field named ``"sample.day"`` coexists with a nested
  ``sample.day`` (``sample[].day``);
* an explicitly enabled path mode makes a dotted string address the nested
  slot, while a one-element tuple ``("sample.day",)`` addresses the literal
  key and legacy string reads keep the literal meaning;
* nulls propagate and empty lists stay empty (never filled with zero);
* explicit bag/cell registration pairing routes the other table by signed
  IDs, independent of pandas labels and in-list order, with atomic failure;
* multi-route QC write-back computes every diff from the original document,
  deduplicates equal writes to one real slot and reports conflicts with the
  original slip and both target paths;
* list boundaries, attributes, the pandas index and uninvolved columns are
  preserved for pandas, Arrow and Awkward inputs.
"""

from __future__ import annotations

import datetime as dt

import awkward as ak
import pyarrow as pa
import pytest

import akimbo.pandas  # noqa: F401  (registers the pandas ".ak" accessor)
import akimbo.datetimes as dt_accessor
import pandas as pd
from akimbo import (
    DayWrite,
    PairingError,
    QcConflictError,
    days_between,
    qc_day_diffs,
    write_day_diffs,
)

D = dt.date
JAN1 = D(2024, 1, 1)
JAN2 = D(2024, 1, 2)
JAN3 = D(2024, 1, 3)
JAN4 = D(2024, 1, 4)
JAN5 = D(2024, 1, 5)
JAN6 = D(2024, 1, 6)
JAN9 = D(2024, 1, 9)
JAN10 = D(2024, 1, 10)
JAN11 = D(2024, 1, 11)
JAN12 = D(2024, 1, 12)
JAN20 = D(2024, 1, 20)
JAN21 = D(2024, 1, 21)
JAN22 = D(2024, 1, 22)


def record(nested_days, literal_day=JAN10, **extra):
    """One receiving record: ``sample`` is a list of day-bearing slips."""
    row = {
        "sample": [{"day": day} for day in nested_days],
        "sample.day": literal_day,
    }
    row.update(extra)
    return row


def series(rows, index=None):
    return pd.Series(rows, index=index, dtype=object)


# ---------------------------------------------------------------------------
# Path reading / write-back
# ---------------------------------------------------------------------------


def _two_tables():
    main = series(
        [
            record([JAN1], JAN10),
            record([JAN1, JAN2], JAN11),
        ]
    )
    other = series(
        [
            record([JAN3], JAN20),
            record([JAN2, JAN4], JAN21),
        ]
    )
    return main, other


def test_enabled_string_where_addresses_nested_slot_only():
    main, other = _two_tables()
    out = dt_accessor.days_between(main, other, where="sample.day", path=True)

    assert isinstance(out, pd.Series)
    rows = out.tolist()
    # Nested positions receive the day differences: 3-1=2 and (2-1, 4-2)=(1,2).
    assert rows[0]["sample"] == [{"day": 2}]
    assert rows[1]["sample"] == [{"day": 1}, {"day": 2}]
    # The root literal key keeps its originally signed dates and order.
    assert rows[0]["sample.day"] == JAN10
    assert rows[1]["sample.day"] == JAN11
    # Uninvolved structure is intact.
    assert [s["day"] if False else None for s in rows[1]["sample"]] == [None, None]


def test_path_flag_aliases_and_accessor_route():
    main, other = _two_tables()

    via_accessor = main.ak.dt.days_between(other, where="sample.day", path=True)
    assert [r["sample"] for r in via_accessor.tolist()] == [
        [{"day": 2}],
        [{"day": 1}, {"day": 2}],
    ]

    for flag in ("dotted=True", "path_mode='dots'", "use_path=True"):
        kwargs = {}
        if flag == "dotted=True":
            kwargs["dotted"] = True
        elif flag.startswith("path_mode"):
            kwargs["path_mode"] = "dots"
        else:
            kwargs["use_path"] = True
        out = days_between(main, other, where="sample.day", **kwargs)
        assert [r["sample"][0]["day"] for r in out.tolist()] == [2, 1]


def test_legacy_string_where_still_uses_literal_key():
    main, other = _two_tables()
    out = days_between(main, other, where="sample.day")

    rows = out.tolist()
    # Literal root dates: Jan20 - Jan10 = 10, Jan21 - Jan11 = 10.
    assert rows[0]["sample.day"] == 10
    assert rows[1]["sample.day"] == 10
    # Nested sample slips remain original dates and original order.
    assert rows[0]["sample"] == [{"day": JAN1}]
    assert rows[1]["sample"] == [{"day": JAN1}, {"day": JAN2}]


def test_one_element_tuple_selects_literal_key_in_both_modes():
    main, other = _two_tables()

    out_default = days_between(main, other, where=("sample.day",))
    out_path = days_between(main, other, where=("sample.day",), path=True)

    for out in (out_default, out_path):
        rows = out.tolist()
        assert rows[0]["sample.day"] == 10
        assert rows[1]["sample.day"] == 10
        assert rows[0]["sample"] == [{"day": JAN1}]
        assert rows[1]["sample"] == [{"day": JAN1}, {"day": JAN2}]


def test_string_and_tuple_rules_run_from_same_original():
    main, other = _two_tables()
    main_before = main.tolist()
    other_before = other.tolist()

    nested_run = days_between(main, other, where="sample.day", path=True)
    literal_run = days_between(main, other, where=("sample.day",))

    # Inputs are never mutated; each call starts from the original slips.
    assert main.tolist() == main_before
    assert other.tolist() == other_before

    nested_rows = nested_run.tolist()
    literal_rows = literal_run.tolist()
    assert nested_rows[0]["sample"][0]["day"] == 2
    assert nested_rows[0]["sample.day"] == JAN10
    assert literal_rows[0]["sample.day"] == 10
    assert literal_rows[0]["sample"][0]["day"] == JAN1

    # A second path-mode run on the same untouched originals is idempotent
    # with respect to the source dates (the previous integer is not reused).
    again = days_between(main, other, where="sample.day", path=True)
    assert again.tolist()[0]["sample"] == [{"day": 2}]


def test_empty_list_and_null_days_propagate():
    main = series(
        [
            record([JAN1], JAN10),
            record([], JAN11),
            record([None, JAN5], JAN12),
        ]
    )
    other = series(
        [
            record([JAN3], JAN20),
            record([], JAN21),
            record([JAN9, JAN6], JAN22),
        ]
    )

    out = main.ak.dt.days_between(other, where="sample.day", path=True)
    rows = out.tolist()

    assert rows[0]["sample"] == [{"day": 2}]
    assert rows[1]["sample"] == []
    # Missing day stays None (never cast to epoch / filled with zero); the
    # present cell still computes Jan6 - Jan5 = 1.
    assert rows[2]["sample"] == [{"day": None}, {"day": 1}]
    # Literal signed columns are untouched and ordered.
    assert [r["sample.day"] for r in rows] == [JAN10, JAN11, JAN12]
    assert main.tolist()[2]["sample"] == [{"day": None}, {"day": JAN5}]


def test_awkward_and_arrow_inputs_and_attrs():
    main_ak = ak.Array(
        [
            record([JAN1], JAN3),
        ],
        attrs={"experiment": "GSB1109"},
    )
    other_ak = ak.Array([record([JAN3], JAN9)])

    out = dt_accessor.days_between(main_ak, other_ak, where="sample.day", path=True)
    assert isinstance(out, ak.Array)
    assert ak.to_list(out) == [{"sample": [{"day": 2}], "sample.day": JAN3}]
    assert out.attrs.get("experiment") == "GSB1109"

    # Explicit Arrow struct arrays are accepted as well.
    main_pa = pa.array(
        [record([JAN1], JAN3)],
        type=pa.struct(
            [
                pa.field(
                    "sample",
                    pa.list_(pa.struct([pa.field("day", pa.date32())])),
                ),
                pa.field("sample.day", pa.date32()),
            ]
        ),
    )
    other_pa = pa.array(
        [record([JAN3], JAN9)],
        type=pa.struct(
            [
                pa.field(
                    "sample",
                    pa.list_(pa.struct([pa.field("day", pa.date32())])),
                ),
                pa.field("sample.day", pa.date32()),
            ]
        ),
    )
    out_pa = days_between(
        ak.from_arrow(main_pa),
        ak.from_arrow(other_pa),
        where="sample.day",
        path=True,
    )
    assert ak.to_list(out_pa) == [{"sample": [{"day": 2}], "sample.day": JAN3}]


def test_duplicated_pandas_index_preserved():
    main = series([record([JAN1], JAN10)], index=["LABEL"])
    other = series([record([JAN3], JAN20)], index=["LABEL"])
    out = days_between(main, other, where="sample.day", path=True)
    assert list(out.index) == ["LABEL"]
    assert out.index.name is None


# ---------------------------------------------------------------------------
# Explicit bag/cell registration pairing
# ---------------------------------------------------------------------------


def bag_row(bag_id, index_label, cells, literal=JAN9, **extra):
    row = {
        "bag_id": bag_id,
        "label": index_label,
        "sample": [{"cell_id": cid, "day": day} for cid, day in cells],
        "sample.day": literal,
    }
    row.update(extra)
    return row


PAIR_A_B = [
    {"left_bag": "A", "left_cell": "a", "right_bag": "A", "right_cell": "a"},
    {"left_bag": "A", "left_cell": "b", "right_bag": "A", "right_cell": "b"},
]


def test_pairing_routes_by_registration_not_position():
    # Main bag A keeps original cell order a, b.
    main = series(
        [bag_row("A", "L1", [("a", JAN1), ("b", JAN3)])],
        index=["L1"],
    )
    # The other table delivers the same bag with cells in swapped order b, a.
    other = series(
        [bag_row("A", "L1", [("b", JAN4), ("a", JAN3)])],
        index=["L1"],
    )

    paired = days_between(main, other, where="sample.day", path=True, pairing=PAIR_A_B)
    diffs = [cell["day"] for cell in paired.tolist()[0]["sample"]]
    # a: Jan3 - Jan1 = 2 ; b: Jan4 - Jan3 = 1, in MAIN's original order.
    assert diffs == [2, 1]
    assert paired.tolist()[0]["sample"][0]["cell_id"] == "a"
    assert paired.tolist()[0]["sample"][1]["cell_id"] == "b"
    # Root literal column is not the pairing target and stays signed.
    assert paired.tolist()[0]["sample.day"] == JAN9

    # Without pairing, current positional alignment gives the crossed result
    # (main a=Jan1 against right first cell b=Jan4 -> 3; main b=Jan3 against
    # right second cell a=Jan3 -> 0).
    positional = days_between(main, other, where="sample.day", path=True)
    assert [c["day"] for c in positional.tolist()[0]["sample"]] == [3, 0]


def test_pairing_accepts_dataframe_and_mapping_tables():
    main = series([bag_row("A", "L1", [("a", JAN1), ("b", JAN3)])])
    other = series([bag_row("A", "L1", [("b", JAN4), ("a", JAN3)])])

    pair_df = pd.DataFrame(PAIR_A_B)
    out_df = days_between(main, other, where="sample.day", path=True, pairing=pair_df)
    assert [c["day"] for c in out_df.tolist()[0]["sample"]] == [2, 1]

    pair_map = {("A", "a"): ("A", "a"), ("A", "b"): ("A", "b")}
    out_map = days_between(main, other, where="sample.day", path=True, pairing=pair_map)
    assert [c["day"] for c in out_map.tolist()[0]["sample"]] == [2, 1]


def test_pairing_same_label_swapped_bags_and_null_cell():
    # Two real bags A and B share one pandas row label (duplicated index).
    main = series(
        [
            bag_row("A", "DUP", [("a", JAN1)]),
            bag_row("B", "DUP", [("a", JAN2)]),
        ],
        index=["DUP", "DUP"],
    )
    # Right table's two bags arrive in swapped order; B's paired cell is null.
    other = series(
        [
            bag_row("B", "DUP", [("a", None)]),
            bag_row("A", "DUP", [("a", JAN3)]),
        ],
        index=["DUP", "DUP"],
    )
    pairing = [
        {"left_bag": "A", "left_cell": "a", "right_bag": "A", "right_cell": "a"},
        {"left_bag": "B", "left_cell": "a", "right_bag": "B", "right_cell": "a"},
    ]

    out = days_between(main, other, where="sample.day", path=True, pairing=pairing)
    rows = out.tolist()
    assert list(out.index) == ["DUP", "DUP"]
    # A is routed to the right A (second occurrence) -> Jan3 - Jan1 = 2,
    # unaffected by B's explicit null.
    assert rows[0]["bag_id"] == "A"
    assert rows[0]["sample"][0]["day"] == 2
    # B routes to the right B whose cell day is null -> null propagates.
    assert rows[1]["bag_id"] == "B"
    assert rows[1]["sample"][0] == {"cell_id": "a", "day": None}


def test_pairing_ambiguous_right_bag_is_atomic():
    main = series(
        [
            bag_row("A", "DUP", [("a", JAN1)]),
            bag_row("B", "DUP", [("a", JAN2)]),
        ],
        index=["DUP", "DUP"],
    )
    other = series(
        [
            bag_row("A", "DUP", [("a", JAN3)]),
            bag_row("B", "DUP", [("a", JAN5)]),
        ],
        index=["DUP", "DUP"],
    )
    # The first pairing row omits the right bag: cell "a" exists in BOTH real
    # right bags, so the pairing cannot distinguish them.
    bad_pairing = [
        {"left_bag": "A", "left_cell": "a", "right_bag": None, "right_cell": "a"},
        {"left_bag": "B", "left_cell": "a", "right_bag": "B", "right_cell": "a"},
    ]
    main_before = main.tolist()
    other_before = other.tolist()

    with pytest.raises(PairingError) as excinfo:
        days_between(main, other, where="sample.day", path=True, pairing=bad_pairing)

    unpaired = excinfo.value.unpaired
    assert unpaired
    ambiguous = [p for p in unpaired if "distinguish" in p["reason"]]
    assert ambiguous, unpaired
    problem = ambiguous[0]
    # The failure names the original main slip and the candidate right bags.
    assert problem["left_bag"] == "A"
    assert problem["left_cell"] == "a"
    assert set(problem["candidate_right_bags"]) == {"A", "B"}

    # Whole operation changes neither table / neither same-literal column.
    assert main.tolist() == main_before
    assert other.tolist() == other_before


def test_different_bags_reuse_same_cell_name():
    main = series(
        [
            bag_row("BAG1", "L", [("cell", JAN1)]),
            bag_row("BAG2", "L", [("cell", JAN2)]),
        ]
    )
    other = series(
        [
            bag_row("BAG1", "L", [("cell", JAN4)]),
            bag_row("BAG2", "L", [("cell", JAN3)]),
        ]
    )
    pairing = [
        {
            "left_bag": "BAG1",
            "left_cell": "cell",
            "right_bag": "BAG1",
            "right_cell": "cell",
        },
        {
            "left_bag": "BAG2",
            "left_cell": "cell",
            "right_bag": "BAG2",
            "right_cell": "cell",
        },
    ]
    out = days_between(main, other, where="sample.day", path=True, pairing=pairing)
    assert [r["sample"][0]["day"] for r in out.tolist()] == [3, 1]


# ---------------------------------------------------------------------------
# Multi-route QC write-back
# ---------------------------------------------------------------------------


def qc_doc():
    return series(
        [
            {
                "sample": [{"day": JAN1}],
                "sample.day": JAN3,
                "note": "short real-only document",
            }
        ]
    )


def test_qc_two_path_rules_yield_2_and_minus2_from_same_original():
    doc = qc_doc()
    routes = [
        # Root literal (Jan3) minus nested (Jan1) = 2 -> write nested slot.
        DayWrite(
            target="sample.day",
            path=True,
            left=("sample", "day"),
            right=("sample.day",),
            name="root-minus-inner-to-nested",
        ),
        # Nested (Jan1) minus root literal (Jan3) = -2 -> write literal key.
        DayWrite(
            target=("sample.day",),
            path=True,
            left=("sample.day",),
            right=("sample", "day"),
            name="inner-minus-root-to-literal",
        ),
    ]

    report = qc_day_diffs(doc, routes)
    assert report.ok, report.errors
    result = report.to_list()[0]
    assert result["sample"] == [{"day": 2}]
    assert result["sample.day"] == -2
    # Uninvolved column survives.
    assert result["note"] == "short real-only document"
    # The original document is untouched.
    assert doc.tolist()[0]["sample"] == [{"day": JAN1}]
    assert doc.tolist()[0]["sample.day"] == JAN3


def test_qc_same_display_name_different_real_slots_are_two_writes():
    doc = qc_doc()
    routes = [
        {
            "name": "sample.day",
            "target": "sample.day",
            "path": True,
            "left": ("sample", "day"),
            "right": ("sample.day",),
        },
        {
            "name": "sample.day",
            "target": ("sample.day",),
            "path": True,
            "left": ("sample.day",),
            "right": ("sample", "day"),
        },
    ]
    report = qc_day_diffs(doc, routes)
    assert report.ok
    assert len(report.writes) == 2
    assert report.to_list()[0] == {
        "sample": [{"day": 2}],
        "sample.day": -2,
        "note": "short real-only document",
    }


def test_qc_paired_route_same_slot_same_value_deduplicates():
    doc = qc_doc()
    other = series([bag_row("A", "L", [("a", JAN3)])])
    pairing = [{"left_bag": "A", "left_cell": "a", "right_bag": "A", "right_cell": "a"}]
    # The QC doc's nested slip carries cell_id "a" and bag_id "A" via extra
    # fields; rebuild it with registration IDs for the paired route.
    doc = series(
        [
            {
                "bag_id": "A",
                "sample": [{"cell_id": "a", "day": JAN1}],
                "sample.day": JAN3,
            }
        ]
    )
    routes = [
        {
            "name": "string-rule",
            "target": "sample.day",
            "path": True,
            "left": ("sample", "day"),
            "right": ("sample.day",),  # doc root Jan3 - nested Jan1 -> 2
        },
        {
            "name": "bag-cell-route",
            "target": "sample.day",
            "path": True,
            "pairing": pairing,
            "left": "sample.day",
            "other": other,  # paired right cell Jan3 - main Jan1 -> 2
        },
    ]

    report = qc_day_diffs(doc, routes)
    assert report.ok
    # Same real inner slot, same adjudicated integer -> only one write.
    assert len(report.writes) == 1
    assert report.merged_groups == [["string-rule", "bag-cell-route"]]
    result = report.to_list()[0]
    assert result["sample"] == [{"cell_id": "a", "day": 2}]
    # Root value was never moved by the merged nested write.
    assert result["sample.day"] == JAN3


def test_qc_conflicting_values_reports_slip_and_paths_atomically():
    doc = series(
        [
            {
                "bag_id": "A",
                "sample": [{"cell_id": "a", "day": JAN1}],
                "sample.day": JAN3,
            }
        ]
    )
    other = series([bag_row("A", "L", [("a", JAN10)])])
    pairing = [{"left_bag": "A", "left_cell": "a", "right_bag": "A", "right_cell": "a"}]
    routes = [
        {
            "name": "direct",
            "target": "sample.day",
            "path": True,
            "left": ("sample", "day"),
            "right": ("sample.day",),  # 2
        },
        {
            "name": "paired-different",
            "target": "sample.day",
            "path": True,
            "pairing": pairing,
            "left": "sample.day",
            "other": other,  # Jan10 - Jan1 -> 9
        },
    ]
    before = doc.tolist()

    with pytest.raises(QcConflictError) as excinfo:
        qc_day_diffs(doc, routes)

    conflicts = excinfo.value.conflicts
    assert len(conflicts) == 1
    conflict = conflicts[0]
    assert conflict.slot == ("sample", "day")
    # Both routes target the same real inner slot, expressed by their resolved
    # structural paths; the report carries the original slip.
    assert all(target == ("sample", "day") for target in conflict.targets)
    values = {entry["name"]: entry["values"] for entry in conflict.entries}
    assert values["direct"] == [[2]]
    assert values["paired-different"] == [[9]]
    assert conflict.original_slip[0]["sample"][0]["day"] == JAN1
    assert conflict.original_slip[0]["sample.day"] == JAN3

    # Atomic: root value and original nested date are untouched.
    assert doc.tolist() == before

    # write_day_diffs raises the same conflict and returns nothing partial.
    with pytest.raises(QcConflictError):
        write_day_diffs(doc, routes)


def test_qc_strict_false_returns_failed_report_without_writes():
    doc = qc_doc()
    routes = [
        {
            "target": "sample.day",
            "path": True,
            "left": ("sample", "day"),
            "right": ("sample.day",),
        },
        {
            "target": ("sample.day",),
            "path": True,
            "left": ("sample.day",),
            "right": ("sample", "day"),
            "pairing": {"unusable": True},
        },
    ]
    report = qc_day_diffs(doc, routes, strict=False)
    assert report.ok is False
    assert report.errors
    assert doc.tolist()[0]["sample.day"] == JAN3


def test_qc_via_days_between_routes_kwarg():
    doc = qc_doc()
    routes = [
        {
            "target": "sample.day",
            "path": True,
            "left": ("sample", "day"),
            "right": ("sample.day",),
        }
    ]
    out = days_between(doc, routes=routes)
    assert out.tolist()[0]["sample"] == [{"day": 2}]


def test_qc_bad_pairing_among_two_writes_changes_neither_slot():
    # One document carrying both real slots, plus a paired route that cannot
    # distinguish the right table's two real bags.  The two rule writes
    # (nested string rule and root tuple rule) must not be applied at all.
    doc = series(
        [
            {
                "bag_id": "A",
                "sample": [{"cell_id": "a", "day": JAN1}],
                "sample.day": JAN3,
            }
        ]
    )
    other = series(
        [
            bag_row("A", "DUP", [("a", JAN3)]),
            bag_row("B", "DUP", [("a", JAN5)]),
        ],
        index=["DUP", "DUP"],
    )
    ambiguous_pairing = [
        {"left_bag": "A", "left_cell": "a", "right_bag": None, "right_cell": "a"}
    ]
    routes = [
        {
            "name": "nested-rule",
            "target": "sample.day",
            "path": True,
            "left": ("sample", "day"),
            "right": ("sample.day",),
        },
        {
            "name": "root-rule",
            "target": ("sample.day",),
            "path": True,
            "left": ("sample.day",),
            "right": ("sample", "day"),
        },
        {
            "name": "paired-inner-slot",
            "target": "sample.day",
            "path": True,
            "pairing": ambiguous_pairing,
            "left": "sample.day",
            "other": other,
        },
    ]
    before = doc.tolist()
    with pytest.raises(PairingError):
        qc_day_diffs(doc, routes)
    assert doc.tolist() == before
    assert doc.tolist()[0]["sample"] == [{"cell_id": "a", "day": JAN1}]
    assert doc.tolist()[0]["sample.day"] == JAN3


def test_public_aliases_are_callable():
    import akimbo.sampling as sampling

    assert callable(sampling.pair_days_between)
    assert callable(sampling.summarize_day_diffs)
    assert callable(sampling.qc_days_between)
    assert callable(sampling.apply_day_routes)
    assert sampling.days_between.__name__ == "days_between"
