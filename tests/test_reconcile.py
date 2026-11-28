import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import reconcile


def sample_spec(budget=20):
    with open(
        Path(__file__).resolve().parent.parent / "examples" / "audit_sample.json",
        encoding="utf-8",
    ) as handle:
        spec = json.load(handle)
    spec["budget"] = budget
    return spec


def receipt(file, stripe, row):
    return {"file": file, "stripe": stripe, "row": row}


def test_sample_initial_state_confirms_nothing():
    # 甲 can use time 10 or 11, 乙 only time 11; before the stripe holding the
    # receipt only 甲 can use is read, both orders must stay unconfirmed even
    # though each of them can individually match the verified time-11 row.
    result = reconcile.plan(sample_spec())
    assert result["confirmed_pairs"] == []
    assert result["pending_orders"] == ["甲", "乙"]
    assert result["terminal"] is False


def test_sample_next_read_minimizes_worst_case_cost():
    # Reading b.orc first or c.orc first both cost 5 + 6 in the worst case;
    # the tie is broken by file name, then stripe number.
    result = reconcile.plan(sample_spec())
    assert result["worst_case_remaining_cost"] == 11
    assert result["next_read"] == {"file": "cold/b.orc", "stripe": 0, "cost": 5}
    assert result["budget_sufficient"] is True


def test_sample_after_all_reads_pairs_are_confirmed():
    spec = sample_spec()
    spec["files"][1]["read"] = True
    spec["files"][1]["known_rows"] = [
        {"row": 0, "site": "S", "amount": 100, "time": 10}
    ]
    spec["files"][2]["read"] = True
    spec["files"][2]["known_rows"] = [
        {"row": 0, "site": "S", "amount": 200, "time": 10},
        {"row": 1, "site": "S", "amount": 100, "time": 12},
    ]
    result = reconcile.plan(spec)
    assert result["terminal"] is True
    assert result["worst_case_remaining_cost"] == 0
    assert result["next_read"] is None
    assert result["confirmed_pairs"] == [
        {"order": "乙", "receipt": receipt("cold/a.orc", 0, 0)},
        {"order": "甲", "receipt": receipt("cold/b.orc", 0, 0)},
    ]
    assert result["pending_orders"] == []


def test_column_stats_cannot_be_fabricated_into_a_row():
    # Two rows, per-column min/max known: amount in [100, 200], time in
    # [10, 12].  The joint pairing is invisible until read, so an order for
    # amount 200 at time 12 cannot be confirmed from the statistics alone.
    spec = {
        "budget": 10,
        "columns": {
            "site": {"values": ["S"]},
            "amount": {"values": [100, 200]},
            "time": {"values": [10, 11, 12]},
        },
        "orders": [
            {"id": "丙", "site": "S", "amount": 200, "time_min": 12, "time_max": 12}
        ],
        "files": [
            {
                "file": "cold/c.orc",
                "stripe": 0,
                "cost": 6,
                "rows": 2,
                "stats": {
                    "site": {"values": ["S"]},
                    "amount": {"min": 100, "max": 200},
                    "time": {"min": 10, "max": 12},
                },
            }
        ],
    }
    result = reconcile.plan(spec)
    assert result["confirmed_pairs"] == []
    assert result["next_read"] == {"file": "cold/c.orc", "stripe": 0, "cost": 6}

    # Read it: amount 200 happens to pair with time 12 -> confirmed.
    favourable = json.loads(json.dumps(spec))
    favourable["files"][0]["read"] = True
    favourable["files"][0]["known_rows"] = [
        {"row": 0, "site": "S", "amount": 100, "time": 10},
        {"row": 1, "site": "S", "amount": 200, "time": 12},
    ]
    result = reconcile.plan(favourable)
    assert result["confirmed_pairs"] == [
        {"order": "丙", "receipt": receipt("cold/c.orc", 0, 1)}
    ]

    # Read it: amount 200 pairs with time 10 instead -> order stays pending.
    adverse = json.loads(json.dumps(spec))
    adverse["files"][0]["read"] = True
    adverse["files"][0]["known_rows"] = [
        {"row": 0, "site": "S", "amount": 100, "time": 12},
        {"row": 1, "site": "S", "amount": 200, "time": 10},
    ]
    result = reconcile.plan(adverse)
    assert result["terminal"] is True
    assert result["confirmed_pairs"] == []
    assert result["pending_orders"] == ["丙"]


def test_one_receipt_cannot_clear_two_orders():
    spec = {
        "columns": {
            "site": {"values": ["S"]},
            "amount": {"values": [100]},
            "time": {"values": [11]},
        },
        "orders": [
            {"id": "甲", "site": "S", "amount": 100, "time_min": 11, "time_max": 11},
            {"id": "乙", "site": "S", "amount": 100, "time_min": 11, "time_max": 11},
        ],
        "files": [
            {
                "file": "cold/a.orc",
                "stripe": 0,
                "cost": 1,
                "rows": 1,
                "read": True,
                "known_rows": [{"row": 0, "site": "S", "amount": 100, "time": 11}],
            }
        ],
    }
    result = reconcile.plan(spec)
    assert result["terminal"] is True
    assert result["confirmed_pairs"] == []
    assert result["pending_orders"] == ["甲", "乙"]


def test_low_budget_reports_ambiguous_orders_and_two_witnesses():
    result = reconcile.plan(sample_spec(budget=5))
    assert result["budget_sufficient"] is False
    ambiguity = result["ambiguity"]
    assert ambiguity["orders"] == ["甲", "乙"]
    witnesses = ambiguity["witnesses"]
    assert len(witnesses) == 2
    # Both witnesses agree with the verified row and the stripe statistics.
    for witness in witnesses:
        rows = {
            (r["file"], r["stripe"], r["row"]): r["values"] for r in witness["rows"]
        }
        assert rows[("cold/a.orc", 0, 0)]["time"] == 11
        assert rows[("cold/b.orc", 0, 0)]["time"] in (10, 12)
        amounts = sorted(rows[("cold/c.orc", 0, i)]["amount"] for i in (0, 1))
        times = sorted(rows[("cold/c.orc", 0, i)]["time"] for i in (0, 1))
        assert amounts == [100, 200]
        assert times == [10, 12]
    # The two witnesses support different confirmed outcomes.
    assert witnesses[0]["essential_pairs"] != witnesses[1]["essential_pairs"]


def test_equal_cost_plans_break_ties_by_file_then_stripe():
    spec = {
        "columns": {
            "site": {"values": ["S"]},
            "amount": {"values": [100]},
            "time": {"values": [10, 11]},
        },
        "orders": [
            {"id": "甲", "site": "S", "amount": 100, "time_min": 10, "time_max": 10}
        ],
        "files": [
            {
                "file": "z.orc",
                "stripe": 0,
                "cost": 3,
                "rows": 1,
                "stats": {"time": {"values": [10, 11]}},
            },
            {
                "file": "a.orc",
                "stripe": 1,
                "cost": 3,
                "rows": 1,
                "stats": {"time": {"values": [10, 11]}},
            },
        ],
    }
    result = reconcile.plan(spec)
    assert result["worst_case_remaining_cost"] == 6
    assert result["next_read"] == {"file": "a.orc", "stripe": 1, "cost": 3}


def test_null_values_never_match():
    spec = {
        "columns": {
            "site": {"values": ["S"]},
            "amount": {"values": [100]},
            "time": {"values": [11], "nullable": True},
        },
        "orders": [
            {"id": "甲", "site": "S", "amount": 100, "time_min": 11, "time_max": 11}
        ],
        "files": [
            {
                "file": "n.orc",
                "stripe": 0,
                "cost": 4,
                "rows": 1,
                "stats": {"time": {"values": [11], "has_null": True}},
            }
        ],
    }
    planner = reconcile.Planner(spec)
    assert len(planner.fillings[0]) == 2  # time 11 or null
    result = planner.plan()
    assert result["confirmed_pairs"] == []
    assert result["next_read"] == {"file": "n.orc", "stripe": 0, "cost": 4}


def test_known_row_violating_stats_is_rejected():
    spec = sample_spec()
    spec["files"][1]["known_rows"] = [
        {"row": 0, "site": "S", "amount": 100, "time": 11}
    ]
    with pytest.raises(reconcile.InputError):
        reconcile.plan(spec)


def test_inconsistent_stats_are_rejected():
    spec = {
        "columns": {
            "site": {"values": ["S"]},
            "amount": {"values": [100]},
            "time": {"values": [10, 11]},
        },
        "orders": [],
        "files": [
            {
                "file": "x.orc",
                "stripe": 0,
                "cost": 1,
                "rows": 1,
                "stats": {"time": {"min": 10, "max": 11}},
            }
        ],
    }
    # A single row can never attain both min 10 and max 11.
    with pytest.raises(reconcile.InputError):
        reconcile.plan(spec)
