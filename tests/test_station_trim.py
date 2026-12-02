"""Tests for the station centroid ledger / half-open trimmed-window engine.

The numeric fixture mirrors GSB1109-PERSONAL-43913:
- 站甲: centers 0 (w=2), 10 (w=2), identity transform.
- 站乙: centers 2 (w=1), 4 (w=1), transform 10 - 2*x (reversed old scale).
- 旧站丙: one legacy center 10 (w=3), transform 40 - 3*x, which maps to 10
  and ties exactly with 站甲's high center.
"""

import json
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import pytest

from tdigest.station_trim import (
    NegativeWeightError,
    REASON_ALL_ZERO_WEIGHT,
    REASON_EMPTY_INPUT,
    REASON_EMPTY_WINDOW,
    StationLedgerError,
    build_ledger,
    evaluate_window,
    format_fraction_decimal,
    parse_stations,
    report_to_dict,
    run_report,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

STATION_A = {
    "station": "甲",
    "transform": {"a": 1, "b": 0},
    "centers": [{"c": 0, "w": 2}, {"c": 10, "w": 2}],
}

STATION_B = {
    "station": "乙",
    "transform": {"a": -2, "b": 10},
    "centers": [{"c": 2, "w": 1}, {"c": 4, "w": 1}],
}

# 乙's rule written exactly as the business brief states it.
STATION_B_EXPR = {
    "station": "乙",
    "transform": "10 - 2*x",
    "centers": [{"c": 2, "w": 1}, {"c": 4, "w": 1}],
}

STATION_C = {
    "station": "丙旧站",
    "transform": "40 - 3*x",  # raw center 10 -> 40 - 30 = 10, ties 甲@10
    "centers": [{"c": 10, "w": 3}],
}

AB_PAYLOAD = {"stations": [STATION_A, STATION_B]}
FULL_PAYLOAD = {"stations": [STATION_A, STATION_B, STATION_C]}

F = Fraction


def expand_integer_points(payload):
    """Direct small-integer weight expansion of transformed points."""
    expanded = []
    for station in parse_stations(payload):
        for center in station.centers:
            value = station.transform(center.raw_center)
            assert center.weight.denominator == 1
            expanded.extend([value] * int(center.weight))
    return sorted(expanded)


def test_station_b_reverses_scale_and_maps_centers():
    ledger = build_ledger(parse_stations(AB_PAYLOAD))
    by_value = {g.value: g.group_weight for g in ledger.groups}
    assert list(by_value) == [F(0), F(2), F(6), F(10)]
    assert by_value[F(2)] == 1  # raw c=4 -> 10 - 8
    assert by_value[F(6)] == 1  # raw c=2 -> 10 - 4
    assert ledger.total_weight == 6
    assert ledger.submitted_weight_by_station == {"甲": F(4), "乙": F(2)}
    # Expression-form transform is equivalent to the a/b form.
    expr_ledger = build_ledger(parse_stations({"stations": [STATION_A, STATION_B_EXPR]}))
    assert [(p.value, p.weight) for p in expr_ledger.points if p.station_id == "乙"] == [
        (F(6), F(1)),
        (F(2), F(1)),
    ]


def test_gap_window_ab_matches_direct_integer_expansion():
    # Window cut at rank 2, exactly between 甲's merged mass at 0 (w=2,
    # span [0,2)) and 乙's transformed center at 2 (w=1, span [2,3)).
    # Percentile bounds: rank [2, 6) on W=6 -> [100/3 %, 100 %).
    report = run_report(AB_PAYLOAD, [(F(100, 3), F(100))])
    assert report.status == "ok"
    result = report.windows[0]
    assert result.rank_left == F(2)
    assert result.rank_right == F(6)
    assert result.adopted_weight == F(4)
    assert result.mean == F(7)  # (2 + 6 + 10 + 10) / 4

    expanded = expand_integer_points(AB_PAYLOAD)
    assert expanded == [F(0), F(0), F(2), F(6), F(10), F(10)]
    direct_mean = sum(expanded[2:6], F(0)) / len(expanded[2:6])
    assert direct_mean == result.mean == F(7)

    assert result.station_weights == {"甲": F(2), "乙": F(2)}
    assert result.station_numerators == {"甲": F(20), "乙": F(8)}


def test_full_range_ab_mean_matches_expansion():
    result = evaluate_window(build_ledger(parse_stations(AB_PAYLOAD)), 0, 100)
    assert result.mean == F(14, 3)  # 28 / 6
    expanded = expand_integer_points(AB_PAYLOAD)
    assert sum(expanded, F(0)) / len(expanded) == F(14, 3)
    assert result.adopted_weight == 6


def test_headline_window_tie_split_gives_decimal_station_contributions():
    # Full pool W=9. Headline half-open percentile range
    # [200/9 %, 700/9 %) maps to rank [2, 7):
    #   rank 2 = exact edge between 甲@0 mass [0,2) and 乙@2 block [2,3);
    #   rank 7 cuts 3 units into the 甲(2)+丙(3) tied group at value 10,
    #   whose span is [4, 9).
    report = run_report(FULL_PAYLOAD, [(F(200, 9), F(700, 9))])
    assert report.status == "ok"
    result = report.windows[0]

    assert result.rank_left == F(2)
    assert result.rank_right == F(7)
    assert result.adopted_weight == F(5)
    assert result.adopted_numerator == F(38)
    assert result.mean == F(38, 5) == F("7.6")

    # Pro-rata split of the 3-unit tied slice by weights 2:3.
    assert result.station_weights == {"丙旧站": F(9, 5), "甲": F(6, 5), "乙": F(2)}
    assert result.station_numerators == {"丙旧站": F(18), "甲": F(12), "乙": F(8)}
    assert format_fraction_decimal(result.station_weights["甲"]) == "1.2"
    assert format_fraction_decimal(result.station_weights["丙旧站"]) == "1.8"

    tie_slice = next(s for s in result.slices if s.value == F(10))
    assert tie_slice.group_weight == F(5)
    assert tie_slice.slice_weight == F(3)
    alloc = {a.station_id: a.share_weight for a in tie_slice.allocations}
    assert alloc == {"甲": F(6, 5), "丙旧站": F(9, 5)}

    # Independent brute-force expansion of the small integer weights.
    expanded = expand_integer_points(FULL_PAYLOAD)
    assert expanded == [F(0), F(0), F(2), F(6)] + [F(10)] * 5
    assert sum(expanded[2:7], F(0)) / len(expanded[2:7]) == F(38, 5)


def test_tie_split_is_invariant_to_source_order():
    window = [(F(200, 9), F(700, 9))]

    base = run_report(FULL_PAYLOAD, window).windows[0]
    permuted_payload = {
        "stations": [
            dict(STATION_C, centers=list(reversed(STATION_C["centers"]))),
            dict(STATION_B_EXPR, centers=list(reversed(STATION_B_EXPR["centers"]))),
            dict(STATION_A, centers=list(reversed(STATION_A["centers"]))),
        ]
    }
    permuted = run_report(permuted_payload, window).windows[0]

    assert permuted.mean == base.mean
    assert permuted.adopted_weight == base.adopted_weight
    assert permuted.station_weights == base.station_weights
    assert permuted.station_numerators == base.station_numerators

    # Pure tie case: one value shared by stations with weights 2 and 3.
    tie_only = {
        "stations": [
            {"station": "X", "centers": [{"c": 1, "w": 2}]},
            {"station": "Y", "transform": "0 + 1*x", "centers": [{"c": 1, "w": 3}]},
        ]
    }
    ledger = build_ledger(parse_stations(tie_only))
    cut_tail = evaluate_window(ledger, F(20), 100)  # rank [1,5): slice d=4
    assert cut_tail.mean == F(1)
    assert cut_tail.station_weights == {"X": F(8, 5), "Y": F(12, 5)}
    cut_prefix = evaluate_window(ledger, 0, F(80))  # rank [0,4): slice d=4
    assert cut_prefix.station_weights == {"X": F(8, 5), "Y": F(12, 5)}

    reversed_order = {"stations": list(reversed(tie_only["stations"]))}
    reversed_result = evaluate_window(build_ledger(parse_stations(reversed_order)), F(20), 100)
    assert reversed_result.station_weights == cut_tail.station_weights


def test_half_open_edges_include_lower_exclude_upper():
    ledger = build_ledger(parse_stations(AB_PAYLOAD))

    # [0, rank2) -> only 甲@0 block; upper edge at the block end excludes
    # the 乙@2 point that starts exactly at rank 2.
    low = evaluate_window(ledger, 0, F(100, 3))
    assert low.adopted_weight == F(2)
    assert low.mean == F(0)
    assert low.station_weights == {"甲": F(2)}

    # [rank2, rank3) -> exactly 乙's transformed center at value 2.
    middle = evaluate_window(ledger, F(100, 3), F(50))
    assert middle.adopted_weight == F(1)
    assert middle.mean == F(2)
    assert middle.station_weights == {"乙": F(1)}

    # Lower edge exactly at a block start includes that block: rank [3,6)
    # covers 乙@6 (w=1) and 甲@10 (w=2) -> (6 + 20) / 3 = 26/3.
    assert evaluate_window(ledger, F(50), F(100)).mean == F(26, 3)


def test_boundary_cutting_a_center_counts_segment_weight():
    payload = {
        "stations": [
            {"station": "单站", "centers": [{"c": 0, "w": 4}, {"c": 10, "w": 4}]}
        ]
    }
    ledger = build_ledger(parse_stations(payload))
    # W=8; [25%,75%) -> rank [2,6), cutting both center spans in half.
    result = evaluate_window(ledger, 25, 75)
    assert result.rank_left == F(2)
    assert result.rank_right == F(6)
    assert result.adopted_weight == F(4)
    assert result.mean == F(5)
    assert result.station_weights == {"单站": F(4)}
    values = {s.value: s.slice_weight for s in result.slices}
    assert values == {F(0): F(2), F(10): F(2)}


def test_quartile_windows_conserve_weight_and_numerator():
    report = run_report(FULL_PAYLOAD, [(0, 25), (25, 50), (50, 75), (75, 100)])
    assert all(w.status == "ok" for w in report.windows)

    total_weight = sum((w.adopted_weight for w in report.windows), F(0))
    total_num = sum((w.adopted_numerator for w in report.windows), F(0))
    assert total_weight == report.ledger.total_weight == F(9)
    # Pooled numerator: 0*2 + 2*1 + 6*1 + 10*(2+3) = 58.
    assert total_num == F(58)

    stations = report.ledger.submitted_weight_by_station
    for station, submitted in stations.items():
        used = sum(
            (w.station_weights.get(station, F(0)) for w in report.windows), F(0)
        )
        assert used == submitted

    # Every window mean is internally consistent.
    for w in report.windows:
        assert w.mean == w.adopted_numerator / w.adopted_weight


def test_empty_input_gives_distinct_no_value_reason():
    report = run_report([], [(0, 100)])
    assert report.status == "no_value"
    assert report.reason == REASON_EMPTY_INPUT
    assert "空输入" in report.message
    window = report.windows[0]
    assert window.status == "no_value"
    assert window.reason == REASON_EMPTY_INPUT
    assert window.mean is None
    assert window.adopted_weight == 0

    report_dict = report_to_dict(report)
    assert report_dict["reason"] == "empty_input"


def test_all_zero_weight_sources_give_other_no_value_reason():
    payload = {
        "stations": [
            {"station": "零重站丁", "centers": [{"c": 1, "w": 0}, {"c": 2, "w": 0}]},
            {"station": "空中心站戊", "centers": []},
        ]
    }
    report = run_report(payload, [(0, 100)])
    assert report.status == "no_value"
    assert report.reason == REASON_ALL_ZERO_WEIGHT
    assert "权重均为 0" in report.message
    assert report.windows[0].reason == REASON_ALL_ZERO_WEIGHT
    assert report.windows[0].mean is None

    # A single all-zero station through evaluate_window has the same reason.
    ledger = build_ledger(parse_stations({"stations": [{"station": "丁", "centers": [{"c": 1, "w": 0}]}]}))
    result = evaluate_window(ledger, 0, 100)
    assert result.status == "no_value"
    assert result.reason == REASON_ALL_ZERO_WEIGHT


def test_negative_weight_raises_naming_original_center():
    # Transform would map raw c=5 to 10 - 2*5 = 0, but the error must name
    # the original center c=5 (pre-transform), not the transformed value.
    payload = {
        "stations": [
            {"station": "问题站己", "transform": "10 - 2*x",
             "centers": [{"c": 5, "w": -2}]}
        ]
    }
    with pytest.raises(NegativeWeightError) as excinfo:
        run_report(payload, [(0, 100)])
    err = excinfo.value
    assert err.station_id == "问题站己"
    assert err.raw_center == 5
    assert err.weight == -2
    message = str(err)
    assert "原中心" in message
    assert "c=5" in message
    assert "问题站己" in message


def test_degenerate_window_is_no_value():
    ledger = build_ledger(parse_stations(AB_PAYLOAD))
    result = evaluate_window(ledger, 50, 50)
    assert result.status == "no_value"
    assert result.reason == REASON_EMPTY_WINDOW


def test_invalid_percentile_bounds_raise():
    ledger = build_ledger(parse_stations(AB_PAYLOAD))
    with pytest.raises(StationLedgerError):
        evaluate_window(ledger, -1, 50)
    with pytest.raises(StationLedgerError):
        evaluate_window(ledger, 80, 20)


def test_cli_canonical_demo_reports_all_required_checks():
    script_path = REPO_ROOT / "station_trim_report.py"
    assert script_path.exists()

    proc = subprocess.run(
        [sys.executable, str(script_path)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    output = proc.stdout
    assert "38/5" in output          # headline mean 7.6 exact fraction
    assert "1.2" in output           # 甲 boundary share
    assert "1.8" in output           # 丙 boundary share
    assert "均值 = 7" in output       # A+B expansion cross-check mean
    assert "空输入" in output
    assert "权重均为 0" in output
    assert "c=5" in output            # negative-weight original center report
    assert "未对 t-digest 做再压缩" in output


def test_cli_json_fixture_mode():
    fixture_path = REPO_ROOT / "station_trim_fixture.json"
    script_path = REPO_ROOT / "station_trim_report.py"
    assert fixture_path.exists() and script_path.exists()

    payload = json.loads(fixture_path.read_text(encoding="utf-8"))
    assert [s["station"] for s in payload["stations"]] == ["甲", "乙", "丙旧站"]

    proc = subprocess.run(
        [sys.executable, str(script_path), str(fixture_path)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert "38/5" in proc.stdout
    assert "1.2" in proc.stdout
    assert "1.8" in proc.stdout

    json_proc = subprocess.run(
        [sys.executable, str(script_path), str(fixture_path), "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert json_proc.returncode == 0, json_proc.stderr
    data = json.loads(json_proc.stdout)
    headline = data["windows"][0]
    assert headline["mean"]["fraction"] == "38/5"
    assert headline["station_weights"]["甲"] == "6/5"
    assert headline["station_weights"]["丙旧站"] == "9/5"
