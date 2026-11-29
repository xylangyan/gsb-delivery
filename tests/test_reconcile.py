import pytest

from tdigest import TDigest
from tdigest.reconcile import (
    Archive,
    ArchiveError,
    CentroidLedger,
    Report,
    range_extrema,
    reconcile,
)


def digest_dict(centroids):
    total = sum(c for _, c in centroids)
    return {
        "n": float(total),
        "delta": 0.01,
        "K": 25,
        "centroids": [{"m": float(m), "c": float(c)} for m, c in centroids],
    }


def ledger_row(count, total, minimum, maximum):
    return {
        "count": count,
        "sum": total,
        "minimum": minimum,
        "maximum": maximum,
    }


def check_witness(archive_data, witness, reports):
    digests, ledgers = archive_data
    for group, rows in ledgers.items():
        for index, row in enumerate(rows):
            counts = witness[group][index]
            assert sum(counts.values()) == row["count"]
            assert sum(v * c for v, c in counts.items()) == row["sum"]
            if row["count"]:
                assert min(counts) == row["minimum"]
                assert max(counts) == row["maximum"]
    for report in reports:
        if isinstance(report, Report):
            groups, lo, hi, count = (report.groups, report.lo,
                                     report.hi, report.count)
        else:
            groups, lo, hi, count = (report["groups"], report["lo"],
                                     report["hi"], report["count"])
        observed = 0
        for group in groups:
            for counts in witness[group].values():
                observed += sum(c for v, c in counts.items() if lo <= v <= hi)
        assert observed == count


def east_archive():
    digests = {"east": digest_dict([(5.0, 4)])}
    ledgers = {"east": [ledger_row(4, 20, 0, 10)]}
    return digests, ledgers


def test_east_station_example_each_report_alone_feasible():
    digests, ledgers = east_archive()
    report_a = {"groups": ("east",), "lo": 0, "hi": 4, "count": 1}
    report_b = {"groups": ("east",), "lo": 0, "hi": 6, "count": 2}

    result_a = reconcile(digests, ledgers, [report_a])
    result_b = reconcile(digests, ledgers, [report_b])
    assert result_a.compatible and result_b.compatible
    check_witness((digests, ledgers), result_a.witness, result_a.reports)
    check_witness((digests, ledgers), result_b.witness, result_b.reports)


def test_east_station_example_jointly_incompatible():
    digests, ledgers = east_archive()
    reports = [
        {"groups": ("east",), "lo": 0, "hi": 4, "count": 1},
        {"groups": ("east",), "lo": 0, "hi": 6, "count": 2},
    ]
    result = reconcile(digests, ledgers, reports)
    assert not result.compatible
    assert result.witness is None
    assert result.standalone == [True, True]
    assert result.incompatible_reports == []


def test_east_station_range_query_pinned_to_three():
    digests, ledgers = east_archive()
    report_a = {"groups": ("east",), "lo": 0, "hi": 4, "count": 1}
    query = range_extrema(digests, ledgers, [report_a], 0, 6)
    assert query.minimum == 3
    assert query.maximum == 3
    for witness in (query.min_witness, query.max_witness):
        counts = witness["east"][0]
        assert sum(counts.values()) == 4
        assert sum(v * c for v, c in counts.items()) == 20
        assert min(counts) == 0 and max(counts) == 10
        assert sum(c for v, c in counts.items() if 0 <= v <= 6) == 3
    check_witness((digests, ledgers), query.min_witness,
                  [Report(("east",), 0, 4, 1)])


def test_billion_observation_example():
    n = 1_000_000_000
    total = 500_000_000_000_000_000_000
    digests = {"day": digest_dict([(total / n, n)])}
    ledgers = {"day": [ledger_row(n, total, 0, 1_000_000_000_000)]}
    pinned = {"groups": ("day",), "lo": 0, "hi": 499_999_999_999,
              "count": 1}

    result = reconcile(digests, ledgers, [pinned])
    assert result.compatible
    check_witness((digests, ledgers), result.witness, result.reports)

    query = range_extrema(digests, ledgers, [pinned], 0, 600_000_000_000)
    assert query.minimum == 999_999_999
    assert query.maximum == 999_999_999
    counts = query.min_witness["day"][0]
    assert sum(counts.values()) == n
    assert sum(v * c for v, c in counts.items()) == total
    assert min(counts) == 0 and max(counts) == 1_000_000_000_000
    assert counts[0] == 1


def test_range_extrema_respect_measured_endpoints():
    digests, ledgers = east_archive()
    query = range_extrema(digests, ledgers, [], 0, 6)
    assert query.minimum == 2
    assert query.maximum == 3
    for witness in (query.min_witness, query.max_witness):
        counts = witness["east"][0]
        assert sum(counts.values()) == 4
        assert sum(v * c for v, c in counts.items()) == 20
        assert min(counts) == 0 and max(counts) == 10
    assert sum(c for v, c in query.min_witness["east"][0].items()
               if 0 <= v <= 6) == 2
    assert sum(c for v, c in query.max_witness["east"][0].items()
               if 0 <= v <= 6) == 3


def test_repeated_values_count_with_multiplicity():
    digests = {"g": digest_dict([(2.0, 5)])}
    ledgers = {"g": [ledger_row(5, 10, 1, 3)]}
    result = reconcile(
        digests, ledgers,
        [{"groups": ("g",), "lo": 2, "hi": 2, "count": 5}])
    assert not result.compatible
    assert result.standalone == [False]
    assert result.incompatible_reports == [0]

    feasible = reconcile(
        digests, ledgers,
        [{"groups": ("g",), "lo": 1, "hi": 3, "count": 5}])
    assert feasible.compatible
    assert sum(feasible.witness["g"][0].values()) == 5


def test_multiple_groups_share_observations_and_partial_coverage():
    digests = {
        "a": digest_dict([(5.0, 4)]),
        "b": digest_dict([(7.0, 2)]),
    }
    ledgers = {
        "a": [ledger_row(4, 20, 0, 10)],
        "b": [ledger_row(2, 14, 7, 7)],
    }
    reports = [
        {"groups": ("a",), "lo": 0, "hi": 4, "count": 1},
        {"groups": ("a", "b"), "lo": 0, "hi": 7, "count": 5},
    ]
    result = reconcile(digests, ledgers, reports)
    assert result.compatible
    check_witness((digests, ledgers), result.witness, result.reports)
    assert set(result.witness) == {"a", "b"}
    assert result.witness["b"][0] == {7: 2}

    query = range_extrema(digests, ledgers, reports, 0, 10,
                          groups=("a",))
    assert query.minimum == query.maximum == 4


def test_multi_centroid_positional_alignment():
    digests = {"g": digest_dict([(1.0, 2), (10.0, 3)])}
    ledgers = {
        "g": [
            ledger_row(2, 2, 1, 1),
            ledger_row(3, 30, 9, 11),
        ]
    }
    result = reconcile(
        digests, ledgers,
        [{"groups": ("g",), "lo": 0, "hi": 5, "count": 2}])
    assert result.compatible
    witness = result.witness["g"]
    assert witness[0] == {1: 2}
    assert sum(witness[1].values()) == 3
    check_witness((digests, ledgers), result.witness, result.reports)


def test_centroid_ledger_dataclass_input():
    digests = {"g": digest_dict([(2.0, 4)])}
    ledgers = {"g": [CentroidLedger("g", 0, 4, 8, 0, 4)]}
    result = reconcile(
        digests, ledgers,
        [{"groups": ("g",), "lo": 0, "hi": 4, "count": 4}])
    assert result.compatible


def test_negative_integer_values():
    digests = {"g": digest_dict([(-2.5, 4)])}
    ledgers = {"g": [ledger_row(4, -10, -5, 0)]}
    result = reconcile(
        digests, ledgers,
        [{"groups": ("g",), "lo": -5, "hi": -1, "count": 3}])
    assert result.compatible
    check_witness((digests, ledgers), result.witness, result.reports)


def test_two_value_and_single_value_centroids_have_tight_witnesses():
    digests = {"g": digest_dict([(1.5, 4), (7.0, 2)])}
    ledgers = {
        "g": [ledger_row(4, 6, 1, 2), ledger_row(2, 14, 7, 7)]}
    result = reconcile(
        digests, ledgers,
        [{"groups": ("g",), "lo": 0, "hi": 10, "count": 6}])
    assert result.compatible
    assert result.witness["g"][0] == {1: 2, 2: 2}
    assert result.witness["g"][1] == {7: 2}


def test_archive_error_locates_group_centroid_and_field():
    digests = {"g": digest_dict([(5.0, 4)])}
    bad_ledgers = {"g": [ledger_row(3, 20, 0, 10)]}
    with pytest.raises(ArchiveError) as exc:
        Archive(digests, bad_ledgers)
    assert exc.value.group == "g"
    assert exc.value.centroid == 0
    assert exc.value.field == "count"

    bad_mean = {"g": [ledger_row(4, 21, 0, 10)]}
    with pytest.raises(ArchiveError) as exc:
        Archive(digests, bad_mean)
    assert exc.value.field == "sum"

    with pytest.raises(ArchiveError) as exc:
        Archive(digests, {"g": [ledger_row(4, 20, 0, 10),
                                ledger_row(1, 0, 0, 0)]})
    assert exc.value.centroid is None
    assert exc.value.field == "count"

    with pytest.raises(ArchiveError):
        Archive(digests, {"h": [ledger_row(4, 20, 0, 10)]})

    with pytest.raises(ArchiveError) as exc:
        Archive({"g": {"n": 5.0, "delta": 0.01, "K": 25,
                       "centroids": [{"m": 5.0, "c": 4.0}]}},
                {"g": [ledger_row(4, 20, 0, 10)]})
    assert exc.value.field == "n"


def test_range_query_requires_compatible_submission():
    digests, ledgers = east_archive()
    reports = [
        {"groups": ("east",), "lo": 0, "hi": 4, "count": 1},
        {"groups": ("east",), "lo": 0, "hi": 6, "count": 2},
    ]
    with pytest.raises(ValueError):
        range_extrema(digests, ledgers, reports, 0, 6)


def test_original_digest_dict_still_loads_for_approximate_quantiles():
    digests, _ = east_archive()
    restored = TDigest.from_dict(digests["east"])
    assert restored.n == 4
    assert restored.percentile(50) == 5.0


def test_node_budget_guardrail_raises_instead_of_hanging(monkeypatch):
    import tdigest.reconcile as reconcile_module
    digests, ledgers = east_archive()
    report = {"groups": ("east",), "lo": 0, "hi": 4, "count": 1}
    monkeypatch.setattr(reconcile_module, "MAX_SEARCH_NODES", 0)
    with pytest.raises(reconcile_module.ReconciliationLimitError):
        range_extrema(digests, ledgers, [report], 0, 6)
    # 预算恢复后同一来件正常返回精确结果
    monkeypatch.setattr(reconcile_module, "MAX_SEARCH_NODES", 10_000)
    query = range_extrema(digests, ledgers, [report], 0, 6)
    assert query.minimum == query.maximum == 3
