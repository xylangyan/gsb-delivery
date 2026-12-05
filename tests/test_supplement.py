import numpy as np
import pytest

import resfo
from resfo import (
    And,
    Approval,
    Compare,
    Or,
    Position,
    Station,
    SupplementConflictError,
    SupplementVerificationError,
    issue_supplement,
    plan_supplement,
)
from resfo.supplement import _FrozenValues


def ulp_steps(value, steps):
    for _ in range(steps):
        value = np.nextafter(value, np.inf)
    return value


# The sample from the handover: three DOUB originals A, B, C reached by
# stepping 1.0 up two, one and three ulps. The frozen text reads all of
# them as 1.0.
A = ulp_steps(1.0, 2)
B = ulp_steps(1.0, 1)
C = ulp_steps(1.0, 3)

SAMPLE_RECORDS = [("PRESSURE", np.array([A, B, C]))]
SAMPLE_APPROVALS = [
    Approval(record=0, start=0, stop=1, cost=2),  # A
    Approval(record=0, start=1, stop=2, cost=1),  # B
    Approval(record=0, start=2, stop=3, cost=4),  # C
]
STATION_A = Station("station_a", Compare(Position(0, 0), ">", 1.0))
STATION_B = Station(
    "station_b",
    Or(
        (
            Compare(Position(0, 1), ">", Position(0, 0)),
            Compare(Position(0, 2), ">", Position(0, 0)),
        )
    ),
)


@pytest.fixture
def frozen_sample(tmp_path):
    frozen = tmp_path / "frozen.funrst"
    resfo.write(frozen, SAMPLE_RECORDS, fileformat=resfo.Format.FORMATTED)
    return frozen


def test_frozen_text_reads_all_three_as_one(frozen_sample):
    [(keyword, array)] = resfo.read(frozen_sample)
    assert keyword == "PRESSURE"
    assert list(array) == [1.0, 1.0, 1.0]


def patched_intervals(plan):
    return {(entry.record, entry.start, entry.stop) for entry in plan.entries}


def test_selfish_plans(frozen_sample):
    plan_a = plan_supplement(
        frozen_sample, SAMPLE_RECORDS, SAMPLE_APPROVALS, [STATION_A]
    )
    assert patched_intervals(plan_a) == {(0, 0, 1)}
    assert plan_a.total_cost == 2

    plan_b = plan_supplement(
        frozen_sample, SAMPLE_RECORDS, SAMPLE_APPROVALS, [STATION_B]
    )
    assert patched_intervals(plan_b) == {(0, 1, 2)}
    assert plan_b.total_cost == 1


def test_joint_plan_is_not_the_sum_of_selfish_plans(frozen_sample, tmp_path):
    # The naive sum of the two cheap selfish plans patches A and B, but
    # then B < A and C still reads 1.0, so station_b fails. The joint
    # plan patches A and C at cost 6.
    supplement = tmp_path / "supplement.unrst"
    plan = issue_supplement(
        frozen_sample,
        SAMPLE_RECORDS,
        SAMPLE_APPROVALS,
        [STATION_A, STATION_B],
        supplement,
    )
    assert patched_intervals(plan) == {(0, 0, 1), (0, 2, 3)}
    assert plan.total_cost == 6

    ports = {
        (assignment.station, assignment.position): assignment.port
        for assignment in plan.assignments
    }
    assert ports[("station_a", Position(0, 0))] == "binary"
    assert ports[("station_b", Position(0, 0))] == "binary"
    assert ports[("station_b", Position(0, 1))] == "text"
    assert ports[("station_b", Position(0, 2))] == "binary"

    # The supplement can be reopened through the binary entry and holds
    # the true original values.
    [(keyword, array)] = resfo.read(supplement, fileformat=resfo.Format.UNFORMATTED)
    assert keyword == "PRESSURE"
    assert list(array) == [A, B, C]


def test_signed_text_is_not_touched(frozen_sample, tmp_path):
    before = frozen_sample.read_bytes()
    issue_supplement(
        frozen_sample,
        SAMPLE_RECORDS,
        SAMPLE_APPROVALS,
        [STATION_A, STATION_B],
        tmp_path / "supplement.unrst",
    )
    assert frozen_sample.read_bytes() == before


def test_revoked_permission_gives_true_conflict(frozen_sample, tmp_path):
    approvals = SAMPLE_APPROVALS[:2]  # C's supplement permission revoked
    with pytest.raises(SupplementConflictError) as excinfo:
        issue_supplement(
            frozen_sample,
            SAMPLE_RECORDS,
            approvals,
            [STATION_A, STATION_B],
            tmp_path / "supplement.unrst",
        )
    conflict = excinfo.value
    assert conflict.stations == ["station_a", "station_b"]
    # station_a alone needs approval 0 (A), station_b alone needs
    # approval 1 (B); jointly they contradict each other.
    assert conflict.individual_plans == {"station_a": [0], "station_b": [1]}
    # Nothing is written when the stations cannot be jointly satisfied.
    assert not (tmp_path / "supplement.unrst").exists()
    assert resfo.read(frozen_sample)[0][1].tolist() == [1.0, 1.0, 1.0]


def test_same_keyword_twice_is_distinct_positions(tmp_path):
    x = ulp_steps(1.0, 1)
    y = ulp_steps(1.0, 2)
    records = [("DOUB", np.array([x])), ("DOUB", np.array([y]))]
    frozen = tmp_path / "frozen.funrst"
    resfo.write(frozen, records, fileformat=resfo.Format.FORMATTED)

    # The second occurrence must exceed the first; only patching the
    # second record achieves that.
    station = Station("s", Compare(Position(1, 0), ">", Position(0, 0)))
    approvals = [
        Approval(record=0, start=0, stop=1, cost=1),
        Approval(record=1, start=0, stop=1, cost=1),
    ]
    plan = issue_supplement(
        frozen, records, approvals, [station], tmp_path / "supplement.unrst"
    )
    assert [(e.record, e.start, e.stop) for e in plan.entries] == [(1, 0, 1)]
    # First occurrence of keyword "DOUB" within the supplement.
    assert plan.entries[0].occurrence == 0
    ports = {a.position: (a.port, a.occurrence) for a in plan.assignments}
    assert ports[Position(0, 0)] == ("text", 0)
    assert ports[Position(1, 0)] == ("binary", 0)


def test_ties_are_broken_by_sheet_order(tmp_path):
    records = [("PRESSURE", np.array([ulp_steps(1.0, 1)]))]
    frozen = tmp_path / "frozen.funrst"
    resfo.write(frozen, records, fileformat=resfo.Format.FORMATTED)
    station = Station("s", Compare(Position(0, 0), ">", 1.0))
    approvals = [
        Approval(record=0, start=0, stop=1, cost=1),
        Approval(record=0, start=0, stop=1, cost=1),
    ]
    plan = plan_supplement(frozen, records, approvals, [station])
    # Both approvals are interchangeable; the earlier sheet entry wins.
    assert len(plan.entries) == 1
    assert plan.total_cost == 1

    approvals_wide_first = [
        Approval(record=0, start=0, stop=1, cost=1),
        Approval(record=0, start=0, stop=1, cost=2),
    ]
    plan = plan_supplement(frozen, records, approvals_wide_first, [station])
    assert plan.total_cost == 1


def test_station_satisfied_by_text_alone_needs_no_supplement(tmp_path):
    records = [("PRESSURE", np.array([2.0]))]
    frozen = tmp_path / "frozen.funrst"
    resfo.write(frozen, records, fileformat=resfo.Format.FORMATTED)
    station = Station("s", Compare(Position(0, 0), ">", 1.0))
    supplement = tmp_path / "supplement.unrst"
    plan = issue_supplement(
        frozen,
        records,
        [Approval(record=0, start=0, stop=1, cost=1)],
        [station],
        supplement,
    )
    assert plan.entries == ()
    assert plan.total_cost == 0
    assert not supplement.exists()
    assert [a.port for a in plan.assignments] == ["text"]


def test_shared_supplement_is_paid_once(tmp_path):
    records = [("PRESSURE", np.array([ulp_steps(1.0, 1)]))]
    frozen = tmp_path / "frozen.funrst"
    resfo.write(frozen, records, fileformat=resfo.Format.FORMATTED)
    stations = [
        Station("s1", Compare(Position(0, 0), ">", 1.0)),
        Station("s2", Compare(Position(0, 0), ">", 0.5)),
    ]
    plan = plan_supplement(
        frozen, records, [Approval(0, 0, 1, cost=3, shared=True)], stations
    )
    assert plan.total_cost == 3


def test_unshared_supplement_is_paid_per_read_port(tmp_path):
    records = [("PRESSURE", np.array([ulp_steps(1.0, 1)]))]
    frozen = tmp_path / "frozen.funrst"
    resfo.write(frozen, records, fileformat=resfo.Format.FORMATTED)
    stations = [
        Station("s1", Compare(Position(0, 0), ">", 1.0)),
        Station("s2", Compare(Position(0, 0), ">", 0.5)),
    ]
    plan = plan_supplement(
        frozen, records, [Approval(0, 0, 1, cost=3, shared=False)], stations
    )
    assert plan.total_cost == 6


def test_approval_scope_excludes_out_of_scope_stations(tmp_path):
    records = [("PRESSURE", np.array([ulp_steps(1.0, 1)]))]
    frozen = tmp_path / "frozen.funrst"
    resfo.write(frozen, records, fileformat=resfo.Format.FORMATTED)
    station = Station("needy", Compare(Position(0, 0), ">", 1.0))
    approvals = [Approval(0, 0, 1, cost=1, stations=frozenset({"other"}))]
    with pytest.raises(SupplementConflictError) as excinfo:
        plan_supplement(frozen, records, approvals, [station])
    assert excinfo.value.stations == ["needy"]
    assert excinfo.value.individual_plans == {"needy": None}


def test_and_condition_over_narrow_interval_of_long_file(tmp_path):
    # A long file with many keywords of which only a narrow interval of
    # one record is checked.
    records = [("INTEHEAD", np.arange(50, dtype=np.int32))]
    records += [("REALARR", np.full(1000, 0.5, dtype=np.float32)) for _ in range(20)]
    target = np.full(100, 1.0)
    target[42] = ulp_steps(1.0, 1)
    records.append(("DOUBARR", target))
    records += [("TAIL", np.arange(5, dtype=np.int32))]
    frozen = tmp_path / "frozen.funrst"
    resfo.write(frozen, records, fileformat=resfo.Format.FORMATTED)

    doub_record = 21
    station = Station(
        "s",
        And(
            (
                Compare(Position(doub_record, 42), ">", 1.0),
                Compare(Position(doub_record, 7), "==", 1.0),
            )
        ),
    )
    plan = issue_supplement(
        frozen,
        records,
        [Approval(doub_record, 40, 45, cost=2)],
        [station],
        tmp_path / "supplement.unrst",
    )
    assert [(e.record, e.start, e.stop) for e in plan.entries] == [
        (doub_record, 40, 45)
    ]
    assert plan.total_cost == 2
    ports = {a.position: a.port for a in plan.assignments}
    assert ports[Position(doub_record, 42)] == "binary"
    assert ports[Position(doub_record, 7)] == "text"


def test_frozen_values_only_keeps_checked_records(tmp_path):
    records = [
        ("INTEHEAD", np.arange(3, dtype=np.int32)),
        ("DOUBARR", np.array([1.0, 2.0])),
        ("TAIL", np.arange(2, dtype=np.int32)),
    ]
    frozen = tmp_path / "frozen.funrst"
    resfo.write(frozen, records, fileformat=resfo.Format.FORMATTED)
    values = _FrozenValues(frozen, {1}, [kw for kw, _ in records])
    assert set(values._arrays) == {1}
    assert values.value(Position(1, 1)) == 2.0


def test_verify_detects_mismatched_supplement(frozen_sample, tmp_path):
    plan = plan_supplement(
        frozen_sample, SAMPLE_RECORDS, SAMPLE_APPROVALS, [STATION_A, STATION_B]
    )
    bad = tmp_path / "bad.unrst"
    resfo.write(
        bad,
        [("PRESSURE", np.array([1.0, 1.0, 1.0]))],
        fileformat=resfo.Format.UNFORMATTED,
    )
    with pytest.raises(SupplementVerificationError):
        plan.verify(frozen_sample, bad)


def test_position_out_of_range_raises(tmp_path):
    records = [("PRESSURE", np.array([1.0]))]
    frozen = tmp_path / "frozen.funrst"
    resfo.write(frozen, records, fileformat=resfo.Format.FORMATTED)
    station = Station("s", Compare(Position(0, 5), ">", 1.0))
    with pytest.raises(ValueError, match="out of range"):
        plan_supplement(frozen, records, [], [station])
    station = Station("s", Compare(Position(3, 0), ">", 1.0))
    with pytest.raises(ValueError, match="unknown record"):
        plan_supplement(frozen, records, [], [station])
