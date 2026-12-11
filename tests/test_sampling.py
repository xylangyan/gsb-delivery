from __future__ import (absolute_import, division, print_function,
                        unicode_literals)

import pytest

from slicerator import Slicerator
from slicerator.sampling import (
    BRACKETED, EXACT, PENDING, ROLE_LOWER, ROLE_UPPER,
    Adoption, CatalogRevision, Instrument, OfflinePackage, Page,
    PackageInfeasibleError, PendingVerificationError, ReadLedger,
    SampleStore, SamplingArchive, finalize_page_query,
)


# Initial catalog: A, B, C, D registered at 0, 4, 6, 9 seconds. A, B, D are
# valid; C is not yet confirmed.
V1_ENTRIES = [
    ('A', 0, True, 'source-A-v1'),
    ('B', 4, True, 'source-B-v1'),
    ('C', 6, False, 'source-C-v1'),
    ('D', 9, True, 'source-D-v1'),
]

# 甲页 D、C、B、B (reverse listing with B repeated on two positions);
# 乙页 A、D.
JIA_ENTRIES = ['D', 'C', 'B', 'B']
YI_ENTRIES = ['A', 'D']


def build_v1():
    return CatalogRevision.from_tuples('v1', V1_ENTRIES)


def build_store(*extra):
    values = {'A': 'value-A', 'B': 'value-B', 'C': 'value-C',
              'D': 'value-D', 'E': 'value-E', 'F': 'value-F'}
    values.update(extra)
    return SampleStore(values)


def build_pages():
    return Page('jia', JIA_ENTRIES), Page('yi', YI_ENTRIES)


def test_page_lookup_at_five_uses_authorized_valid_samples_only():
    revision = build_v1()
    jia, yi = build_pages()

    jia_plan = jia.plan(5, revision)
    yi_plan = yi.plan(5, revision)

    # 甲得到 B、D: invalid C is skipped; the two B positions share one sample.
    assert jia_plan.status == BRACKETED
    assert jia_plan.samples == frozenset({'B', 'D'})
    lower, upper = jia_plan.ends
    assert (lower.sample, lower.role, lower.position) == ('B', ROLE_LOWER, 2)
    assert (upper.sample, upper.role, upper.position) == ('D', ROLE_UPPER, 0)
    assert lower.deviation == 1 and upper.deviation == 4

    # 乙得到 A、D, and nothing is borrowed from 甲.
    assert yi_plan.status == BRACKETED
    assert yi_plan.samples == frozenset({'A', 'D'})
    assert set(yi_plan.samples).issubset(set(YI_ENTRIES))


def test_duplicate_positions_remain_queryable_but_sample_claimed_once():
    revision = build_v1()
    jia, yi = build_pages()
    store = build_store()
    ledger = ReadLedger()
    archive = SamplingArchive()

    # Both page positions of the repeated B stay addressable.
    assert jia[2] == 'B' and jia[3] == 'B'

    finalize_page_query(archive, store, ledger, jia, 5, revision)
    finalize_page_query(archive, store, ledger, yi, 5, revision)

    # B and D are each physically read once only, A adds the third distinct
    # sample; the repeated B costs nothing extra.
    assert ledger.read_count == 3
    assert ledger.samples == frozenset({'A', 'B', 'D'})


def test_metadata_only_plans_read_no_sample_values():
    revision = build_v1()
    jia, yi = build_pages()
    ledger = ReadLedger()

    jia.plan(5, revision)
    yi.plan(5, revision)

    assert ledger.read_count == 0
    assert ledger.samples == frozenset()


def test_missing_either_side_is_pending_and_reads_nothing():
    revision = build_v1()
    store = build_store()
    ledger = ReadLedger()
    archive = SamplingArchive()

    only_above = Page('late', ['D'])          # D@9, no lower end at t=5
    only_below = Page('early', ['A'])         # A@0, no upper end at t=5

    late_plan = only_above.plan(5, revision)
    early_plan = only_below.plan(5, revision)
    assert late_plan.status == PENDING and late_plan.missing == ROLE_LOWER
    assert early_plan.status == PENDING and early_plan.missing == ROLE_UPPER

    with pytest.raises(PendingVerificationError):
        finalize_page_query(archive, store, ledger, only_above, 5, revision)
    with pytest.raises(PendingVerificationError):
        finalize_page_query(archive, store, ledger, only_below, 5, revision)
    assert ledger.read_count == 0
    assert len(archive) == 0


def test_clock_erratum_moves_c_to_five_and_page_uses_only_c():
    v1 = build_v1()
    jia, _ = build_pages()

    v2 = v1.with_erratum('v2-corrected',
                         ('C', 5, True, 'source-C-corrected'))

    # The old revision is immutable: C stays invalid at 6 seconds.
    assert v1.record('C').valid is False
    assert v1.record('C').time == 6

    plan = jia.plan(5, v2)
    assert plan.status == EXACT
    assert plan.samples == frozenset({'C'})
    exact = plan.ends[0]
    assert (exact.sample, exact.position, exact.time) == ('C', 1, 5)
    assert exact.source == 'source-C-corrected'


def test_new_revision_with_e_at_head_uses_only_e_but_old_archives_survive():
    v1 = build_v1()
    jia, _ = build_pages()
    store = build_store()
    archive = SamplingArchive()

    # An actual read finalized under the old revision is snapshotted.
    old_record = finalize_page_query(
        SamplingArchive(), store, ReadLedger(), jia, 5, v1)

    v2 = v1.with_erratum('v2-corrected',
                         ('C', 5, True, 'source-C-corrected'))
    v3 = v2.with_erratum('v3-with-e',
                         ('E', 5, True, 'source-E-v3'))
    jia_v3 = Page('jia-v3', ['E', 'D', 'C', 'B', 'B'])

    plan = jia_v3.plan(5, v3)
    assert plan.status == EXACT
    assert plan.samples == frozenset({'E'})
    assert plan.ends[0].position == 0

    # Reopening the old archive still shows the originals actually adopted,
    # untouched by the later clock erratum.
    reopened = old_record.trace()
    assert {adoption.sample for adoption in reopened} == {'B', 'D'}
    by_sample = {adoption.sample: adoption for adoption in reopened}
    assert by_sample['B'].time == 4 and by_sample['D'].time == 9
    assert by_sample['B'].value == 'value-B'
    assert by_sample['B'].revision == 'v1'
    assert by_sample['D'].source == 'source-D-v1'


def test_first_exact_at_shared_time_wins_and_no_cross_page_borrowing():
    revision = build_v1().with_erratum(
        'shared-time',
        ('E', 5, True, 'source-E'), ('F', 5, True, 'source-F'))
    page = Page('head-f', ['F', 'E', 'B'])

    plan = page.plan(5, revision)
    assert plan.status == EXACT
    # Multiple genuine originals at t=5: the first page entry is the hit.
    assert plan.samples == frozenset({'F'})
    assert plan.ends[0].position == 0

    # 乙 is not authorized for B and cannot borrow it from 甲.
    _, yi = build_pages()
    assert yi.plan(5, revision).samples.isdisjoint({'B', 'C'})


def _valid_initial_revision():
    # Fresh offline context: initial 0/4/6/9 timestamps, every sample valid.
    return CatalogRevision.from_tuples('initial-valid', [
        ('A', 0, True, 'source-A'),
        ('B', 4, True, 'source-B'),
        ('C', 6, True, 'source-C'),
        ('D', 9, True, 'source-D'),
    ])


def test_offline_package_two_pages_share_pair_a_d():
    revision = _valid_initial_revision()
    jia = Page('jia', ['A', 'B', 'D'])
    yi = Page('yi', ['A', 'C', 'D'])
    store = build_store()
    archive = SamplingArchive()
    package = OfflinePackage('pkg', (jia, yi), revision, 5, store, archive)

    plan = package.plan()
    assert plan.feasible
    assert plan.pair == ('A', 'D')

    record = package.emit()
    assert record.pair == ('A', 'D')
    # Only two distinct source samples are read for the whole two-page package.
    assert package.ledger.read_count == 2
    assert package.ledger.samples == frozenset({'A', 'D'})
    assert len(record.trace()) == 4  # two ends per page


def test_offline_package_infeasible_writes_nothing_but_single_page_answers():
    revision = _valid_initial_revision()
    jia = Page('jia', ['A', 'B', 'D'])
    yi_new = Page('yi-new', ['A', 'C'])      # 乙新版只见 A、C
    store = build_store()
    archive = SamplingArchive()
    package = OfflinePackage('pkg', (jia, yi_new), revision, 5, store, archive)

    assert not package.plan().feasible
    with pytest.raises(PackageInfeasibleError):
        package.emit()
    # The package cannot be delivered within the two-sample quota: zero reads.
    assert package.ledger.read_count == 0
    assert len(archive) == 0

    # 甲 alone can still answer its own point-in-time query.
    assert jia.plan(5, revision).status == BRACKETED
    assert jia.plan(5, revision).samples == frozenset({'B', 'D'})


def test_offline_package_picks_minimum_total_deviation_pair_b_c():
    revision = _valid_initial_revision()
    jia = Page('jia', ['A', 'B', 'C', 'D'])
    yi = Page('yi', ['A', 'B', 'C', 'D'])
    store = build_store()
    archive = SamplingArchive()
    package = OfflinePackage('pkg', (jia, yi), revision, 5, store, archive)

    plan = package.plan()
    assert plan.feasible
    assert plan.pair == ('B', 'C')
    # Four adopted sample instances, each one second away from t=5.
    assert plan.total_deviation == 4

    record = package.emit()
    assert all(isinstance(adoption, Adoption) for adoption in record.trace())
    assert {adoption.sample for adoption in record.trace()} == {'B', 'C'}
    assert all(adoption.deviation == 1 for adoption in record.trace())
    assert package.ledger.read_count == 2  # two distinct samples only


def test_reopen_package_shows_per_page_values_times_and_sources():
    revision = _valid_initial_revision()
    jia = Page('jia', ['A', 'B', 'C', 'D'])
    yi = Page('yi', ['A', 'B', 'C', 'D'])
    store = build_store()
    archive = SamplingArchive()
    package = OfflinePackage('pkg', (jia, yi), revision, 5, store, archive)
    record = package.emit()

    jia_ends = record.trace('jia')
    assert [end.sample for end in jia_ends] == ['B', 'C']
    assert [end.role for end in jia_ends] == [ROLE_LOWER, ROLE_UPPER]
    assert [end.time for end in jia_ends] == [4, 6]
    assert [end.value for end in jia_ends] == ['value-B', 'value-C']
    assert [end.source for end in jia_ends] == ['source-B', 'source-C']
    assert all(end.page == 'jia' for end in jia_ends)
    assert len(record.trace('yi')) == 2


def test_fresh_package_cannot_reuse_previous_package_samples():
    revision = _valid_initial_revision()
    pages = (Page('jia', ['A', 'B', 'C', 'D']),
             Page('yi', ['A', 'B', 'C', 'D']))
    store = build_store()

    first = OfflinePackage('pkg-1', pages, revision, 5, store,
                           SamplingArchive())
    first.emit()
    assert first.ledger.samples == frozenset({'B', 'C'})

    # A brand-new package starts from an empty read record.
    second = OfflinePackage('pkg-2', pages, revision, 5, store,
                            SamplingArchive())
    assert second.ledger.read_count == 0
    second.emit()
    assert second.ledger.read_count == 2


def test_instrument_and_reverse_slicerator_pages_keep_ordinary_slicing():
    revision = build_v1()
    jia, yi = build_pages()
    instrument = Instrument('instrument-1', (jia, yi))
    assert instrument['jia'] is jia and len(instrument) == 2

    # Ordinary Slicerator behavior is unaffected: reverse and duplicate views.
    assert list(jia.slicerator[::-1]) == ['B', 'B', 'C', 'D']
    assert list(jia.slicerator[[3, 3, 0]]) == ['B', 'B', 'D']

    reversed_page = Page.from_slicerator(
        'reversed', Slicerator(list('ABCD'))[::-1])
    assert reversed_page.entries == ('D', 'C', 'B', 'A')
    # Reverse ordering does not change which authorized ends bracket t=5.
    forward = Page('forward', ['A', 'B', 'C', 'D'])
    valid = _valid_initial_revision()
    assert reversed_page.plan(5, valid).samples == \
        forward.plan(5, valid).samples
