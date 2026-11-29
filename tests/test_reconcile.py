import decimal

import pytest

from babel.reconcile import (
    CountSet,
    FormatSpec,
    LedgerRow,
    ReconcileError,
    Subtotal,
    format_count,
    format_inverse,
    reconcile_ledger,
)

HALF_EVEN = decimal.ROUND_HALF_EVEN
HALF_UP = decimal.ROUND_HALF_UP
DOWN = decimal.ROUND_DOWN

EN_HALF_EVEN = FormatSpec(locale='en_US', rounding=HALF_EVEN)
EN_HALF_UP = FormatSpec(locale='en_US', rounding=HALF_UP)
MK_LONG_DOWN = FormatSpec(locale='mk', format_type='long', rounding=DOWN)


def english_page():
    return [
        LedgerRow('A', '2K'),
        LedgerRow('B', '3K'),
        LedgerRow('C', '1K', bounds=(1000, 1000)),
    ]


def macedonian_ledger(total):
    rows = [
        LedgerRow('r1', '21 милион', bounds=(21000000, 21999999)),
        LedgerRow('r2', '21 милиони', bounds=(21000000, 21999999)),
    ]
    return reconcile_ledger(rows, [MK_LONG_DOWN], [Subtotal(('r1', 'r2'), total)])


class TestEnglishPage:
    def test_batch_does_not_reconcile(self):
        # A and C as well as B and C each have paper subtotals of 3500.
        # A shows 2K (needs ROUND_HALF_EVEN at 2500), B shows 3K (needs
        # ROUND_HALF_UP at 2500); no single setting matches both subtotals.
        result = reconcile_ledger(
            english_page(),
            [EN_HALF_EVEN, EN_HALF_UP],
            [Subtotal(('A', 'C'), 3500), Subtotal(('B', 'C'), 3500)],
        )
        assert not result.is_reconciled
        assert len(result.failures) == 2

    def test_each_subtotal_matches_some_setting(self):
        result_a = reconcile_ledger(
            english_page(), [EN_HALF_EVEN], [Subtotal(('A', 'C'), 3500)],
        )
        assert result_a.is_reconciled
        assert result_a.solutions[0].assignment['A'] == 2500
        result_b = reconcile_ledger(english_page(), [EN_HALF_UP], [Subtotal(('B', 'C'), 3500)])
        assert result_b.is_reconciled
        assert result_b.solutions[0].assignment['B'] == 2500

    def test_possible_counts_singleton_gives_int(self):
        result = reconcile_ledger(english_page(), [EN_HALF_EVEN], [Subtotal(('A', 'C'), 3500)])
        solution = result.solutions[0]
        assert solution.possible_counts('C') == 1000
        assert solution.possible_counts('A') == 2500
        assert solution.verify()

    def test_possible_counts_interval_membership(self):
        result = reconcile_ledger(english_page(), [EN_HALF_EVEN], [])
        solution = result.solutions[0]
        counts = solution.possible_counts('A')
        assert isinstance(counts, CountSet)
        assert 1500 in counts
        assert 2500 in counts
        assert 1499 not in counts
        assert 2501 not in counts


class TestCompactMillionBoundary:
    @pytest.mark.parametrize('rounding', [HALF_EVEN, HALF_UP])
    def test_one_million_starts_at_999500(self, rounding):
        spec = FormatSpec(locale='en_US', rounding=rounding)
        inverse = format_inverse(spec, '1M', 999499, 1000000)
        assert inverse.minimum() == 999500
        assert inverse.maximum() == 1000000
        assert 999499 not in inverse
        assert 999500 in inverse
        assert 1000000 in inverse


class TestFormatInverse:
    def test_interval_set(self):
        inverse = format_inverse(EN_HALF_EVEN, '2K', 0, 10**6)
        assert inverse.minimum() == 1500
        assert inverse.maximum() == 2500
        assert 2000 in inverse
        assert 2501 not in inverse

    def test_rounding_mode_changes_set(self):
        half_up = format_inverse(EN_HALF_UP, '2K', 0, 10**6)
        assert 2500 not in half_up
        assert half_up.maximum() == 2499

    def test_plain_numbers_below_compact_magnitude(self):
        inverse = format_inverse(EN_HALF_UP, '500', 0, 10**6)
        assert inverse.is_singleton()
        assert inverse.singleton_value() == 500

    def test_trillion_wide_range(self):
        inverse = format_inverse(EN_HALF_UP, '1T', 0, 10**12)
        assert inverse.minimum() == 999500000000
        assert 10**12 in inverse

    def test_format_count_round_trip(self):
        for count, expected in [(2500, '2K'), (999500, '1M'), (1000000, '1M')]:
            assert format_count(count, EN_HALF_EVEN) == expected


class TestMacedonianLedgers:
    def test_43M_reconciles_without_common_bucket(self):
        result = macedonian_ledger(43000000)
        assert result.is_reconciled
        solution = result.solutions[0]
        assert solution.verify()
        new_spec = EN_HALF_UP
        # Each row individually can land in 21M or 22M ...
        counts_1 = solution.possible_counts('r1')
        counts_2 = solution.possible_counts('r2')
        for row_counts in (counts_1, counts_2):
            assert not row_counts.intersect(format_inverse(new_spec, '21M')).is_empty()
            assert not row_counts.intersect(format_inverse(new_spec, '22M')).is_empty()
        # ... but no display bucket fits both rows at once.
        assert solution.common_buckets('r1', 'r2', new_spec) == []

    def test_42_8M_only_common_bucket_is_21M(self):
        result = macedonian_ledger(42800000)
        assert result.is_reconciled
        solution = result.solutions[0]
        buckets = solution.common_buckets('r1', 'r2', EN_HALF_UP)
        assert [bucket.display for bucket in buckets] == ['21M']
        bucket = buckets[0]
        assert bucket.verify()
        assert sum(bucket.assignment.values()) == 42800000
        assert bucket.assignment['r1'] % 10 == 1  # displays "21 милион"
        assert bucket.assignment['r2'] % 10 != 1  # displays "21 милиони"

    def test_example_witness_is_accepted(self):
        # The counts 21400001 and 21399999 are one valid solution.
        solution = macedonian_ledger(42800000).solutions[0]
        counts_1 = solution.possible_counts('r1')
        counts_2 = solution.possible_counts('r2')
        assert 21400001 in counts_1
        assert 21399999 in counts_2

    def test_possible_counts_with_gaps(self):
        solution = macedonian_ledger(42800000).solutions[0]
        counts = solution.possible_counts('r1')
        assert isinstance(counts, CountSet)
        assert 21400001 in counts
        assert 21400002 not in counts
        assert 21000011 not in counts  # % 100 == 11 shows "21 милиони"
        counts_2 = solution.possible_counts('r2')
        assert 21399999 in counts_2
        assert 21400001 not in counts_2

    def test_replay_with_babel(self):
        solution = macedonian_ledger(42800000).solutions[0]
        assert format_count(21400001, MK_LONG_DOWN) == '21 милион'
        assert format_count(21399999, MK_LONG_DOWN) == '21 милиони'
        assert solution.verify()


class TestBranchSpecificSettings:
    def test_setting_maps_branches_to_specs(self):
        rows = [
            LedgerRow('a1', '2K', branch='alpha'),
            LedgerRow('b1', '3K', branch='beta'),
        ]
        setting = {
            'alpha': FormatSpec(locale='en_US', rounding=HALF_EVEN),
            'beta': FormatSpec(locale='en_US', rounding=HALF_UP),
        }
        result = reconcile_ledger(rows, [setting], [Subtotal(('a1', 'b1'), 5000)])
        assert result.is_reconciled
        solution = result.solutions[0]
        assert solution.assignment == {'a1': 2500, 'b1': 2500}
        assert solution.spec_for('a1').rounding == HALF_EVEN
        assert solution.spec_for('b1').rounding == HALF_UP

    def test_unknown_branch_fails_the_setting(self):
        rows = [LedgerRow('a1', '2K', branch='alpha')]
        result = reconcile_ledger(rows, [{'beta': EN_HALF_UP}], [])
        assert not result.is_reconciled


class TestSharedSubtotalRows:
    def test_overlapping_subtotals(self):
        # x + y = 6 and y + z = 8 with displays pinning down the values.
        rows = [
            LedgerRow('x', '2K', bounds=(2000, 2000)),
            LedgerRow('y', '4K', bounds=(4000, 4000)),
            LedgerRow('z', '4K', bounds=(4000, 4000)),
        ]
        result = reconcile_ledger(
            rows,
            [EN_HALF_UP],
            [Subtotal(('x', 'y'), 6000), Subtotal(('y', 'z'), 8000)],
        )
        assert result.is_reconciled
        assert result.solutions[0].assignment == {'x': 2000, 'y': 4000, 'z': 4000}

    def test_inconsistent_overlapping_subtotals(self):
        rows = [
            LedgerRow('x', '2K', bounds=(2000, 2000)),
            LedgerRow('y', '4K', bounds=(4000, 4000)),
        ]
        result = reconcile_ledger(
            rows,
            [EN_HALF_UP],
            [Subtotal(('x', 'y'), 6000), Subtotal(('x', 'y'), 6001)],
        )
        assert not result.is_reconciled


class TestBuckets:
    def test_buckets_require_two_distinct_rows(self):
        solution = macedonian_ledger(42800000).solutions[0]
        with pytest.raises(ReconcileError):
            solution.common_buckets('r1', 'r1', EN_HALF_UP)

    def test_bucket_witness_replays_full_ledger(self):
        solution = macedonian_ledger(42800000).solutions[0]
        (bucket,) = solution.common_buckets('r1', 'r2', EN_HALF_UP)
        # The bucket carries a full-ledger assignment and the legacy setting;
        # replaying it with Babel reproduces every original display.
        for key, count in bucket.assignment.items():
            spec = bucket.setting[None]
            row_display = '21 милион' if key == 'r1' else '21 милиони'
            assert format_count(count, spec) == row_display
        assert format_count(bucket.assignment['r1'], bucket.new_spec) == '21M'
        assert format_count(bucket.assignment['r2'], bucket.new_spec) == '21M'


class TestWideRanges:
    def test_trillion_scale_ledger(self):
        rows = [
            LedgerRow('big', '1T', bounds=(0, 10**12)),
            LedgerRow('small', '1K', bounds=(1000, 1000)),
        ]
        result = reconcile_ledger(
            rows, [EN_HALF_UP],
            [Subtotal(('big', 'small'), 10**12 + 1000)],
        )
        assert result.is_reconciled
        solution = result.solutions[0]
        assert solution.possible_counts('big') == 10**12
        assert solution.possible_counts('small') == 1000
        assert solution.verify()

    def test_trillion_scale_buckets(self):
        rows = [
            LedgerRow('p', '1T', bounds=(0, 10**12)),
            LedgerRow('q', '1T', bounds=(0, 10**12)),
        ]
        result = reconcile_ledger(rows, [EN_HALF_UP], [Subtotal(('p', 'q'), 2 * 10**12)])
        assert result.is_reconciled
        buckets = result.solutions[0].common_buckets('p', 'q', EN_HALF_UP)
        assert [bucket.display for bucket in buckets] == ['1T']
        assert buckets[0].verify()


class TestUnderdeterminedComponents:
    def test_search_finds_witness_but_counts_are_not_exact(self):
        rows = [
            LedgerRow('x', '2K', bounds=(2000, 2000)),
            LedgerRow('y', '3K', bounds=(3000, 3000)),
            LedgerRow('z', '4K', bounds=(4000, 4000)),
        ]
        result = reconcile_ledger(rows, [EN_HALF_UP], [Subtotal(('x', 'y', 'z'), 9000)])
        assert result.is_reconciled
        solution = result.solutions[0]
        assert solution.verify()
        with pytest.raises(ReconcileError):
            solution.possible_counts('x')
