"""Tests for the joint two-pavilion scheduling task book."""

from datetime import date, datetime, timedelta, timezone

import pytest

from pyluach.dates import HebrewDate
from pyluach.scheduling import (
    BoundaryTransition,
    Closure,
    ClosureTicket,
    JointScheduler,
    LedgerVersion,
    MemorialDay,
    OperatingWindow,
    PavilionRegistry,
    Permit,
    VisitRequest,
)

UTC = timezone.utc
PAV_A = 'pavilion_a'
PAV_B = 'pavilion_b'


def utc(year, month, day, hour=12, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


@pytest.fixture
def memorial():
    # 14 Adar 5784 -> Purim; a leap year, exercising the Adar renaming.
    return MemorialDay.from_hebrew(5784, 13, 14)


@pytest.fixture
def boundaries():
    # Pavilion A changes business day at 16:30 UTC, pavilion B at 18:00 UTC.
    # Sunset on the prior calendar evening starts the next local business day.
    start = date(2024, 3, 20)
    rows_a = []
    rows_b = []
    for offset in range(10):
        local = start + timedelta(days=offset)
        sunset_evening = local - timedelta(days=1)
        rows_a.append(
            BoundaryTransition(
                PAV_A,
                utc(sunset_evening.year, sunset_evening.month,
                    sunset_evening.day, 16, 30),
                local,
                source=f'A-sunset-table-{local}',
            )
        )
        rows_b.append(
            BoundaryTransition(
                PAV_B,
                utc(sunset_evening.year, sunset_evening.month,
                    sunset_evening.day, 18, 0),
                local,
                source=f'B-sunset-table-{local}',
            )
        )
    return rows_a + rows_b


def make_permit(permit_id, pavilion_id, local_day, window_id, start, end,
                capacity, boundaries, replaces=(), approved=None):
    boundary = next(
        row
        for row in boundaries
        if row.pavilion_id == pavilion_id and row.local_date == local_day
    )
    window = OperatingWindow(window_id, pavilion_id, start, end, capacity)
    return Permit(
        permit_id,
        pavilion_id,
        local_day,
        window,
        boundary,
        replaces=replaces,
        approved_utc=approved or start,
    )


@pytest.fixture
def permits(boundaries):
    return (
        make_permit(
            'pa-1', PAV_A, date(2024, 3, 25), 'wa-1',
            utc(2024, 3, 25, 8), utc(2024, 3, 25, 16), 2, boundaries,
        ),
        make_permit(
            'pa-2', PAV_A, date(2024, 3, 26), 'wa-2',
            utc(2024, 3, 26, 8), utc(2024, 3, 26, 16), 1, boundaries,
        ),
        make_permit(
            'pb-1', PAV_B, date(2024, 3, 25), 'wb-1',
            utc(2024, 3, 25, 9), utc(2024, 3, 25, 17), 2, boundaries,
        ),
    )


@pytest.fixture
def registry(boundaries, permits):
    return PavilionRegistry(boundaries, permits, ())


def ticket(number, pavilion, visitor, memorial, priority=100,
           cross_reference=None, evidence='', instant=None):
    return VisitRequest(
        number,
        pavilion,
        visitor,
        memorial,
        instant or utc(2024, 3, 20, 10),
        priority=priority,
        cross_reference=cross_reference,
        evidence=evidence,
    )


class TestMemorialDay:
    def test_dual_calendar_agreement(self, memorial):
        assert memorial.hebrew == HebrewDate(5784, 13, 14)
        assert memorial.gregorian == memorial.hebrew.to_greg()
        assert memorial.memorial_year == 5784
        assert memorial.is_leap_year is True

    def test_leap_month_name(self, memorial):
        assert memorial.month_name() == 'Adar 2'
        regular_adar = MemorialDay.from_hebrew(5783, 12, 14)
        assert regular_adar.is_leap_year is False
        assert regular_adar.month_name() == 'Adar'

    def test_gregorian_registration(self):
        day = MemorialDay.from_gregorian(2024, 3, 24)
        assert day.source_calendar == 'gregorian'
        assert day.gregorian.tuple() == (2024, 3, 24)
        assert day.hebrew == day.gregorian.to_heb()


class TestBoundary:
    def test_counter_day_before_and_after_sunset(self, registry):
        # 16:00 UTC is still the 25th for pavilion A (sunset 16:30).
        assert registry.counter_day(
            PAV_A, utc(2024, 3, 25, 16, 0)
        ) == date(2024, 3, 25)
        # 17:00 UTC already belongs to the 26th for pavilion A.
        assert registry.counter_day(
            PAV_A, utc(2024, 3, 25, 17, 0)
        ) == date(2024, 3, 26)
        # Pavilion B sunset is 18:00, so 17:00 stays on the 25th.
        assert registry.counter_day(
            PAV_B, utc(2024, 3, 25, 17, 0)
        ) == date(2024, 3, 25)

    def test_boundary_source_is_traceable(self, registry):
        source = registry.boundary_source(PAV_A, utc(2024, 3, 25, 17))
        assert source.local_date == date(2024, 3, 26)
        assert source.source == 'A-sunset-table-2024-03-26'

    def test_permit_window_must_match_declared_day(self, boundaries):
        bad_window = OperatingWindow(
            'bad', PAV_A, utc(2024, 3, 25, 18), utc(2024, 3, 25, 20), 1
        )
        boundary = next(
            row for row in boundaries
            if row.pavilion_id == PAV_A and row.local_date == date(2024, 3, 26)
        )
        with pytest.raises(ValueError):
            PavilionRegistry(
                boundaries,
                [
                    Permit(
                        'bad', PAV_A, date(2024, 3, 25),
                        bad_window, boundary,
                    )
                ],
                (),
            )


class TestDuplicates:
    def test_cross_pavilion_duplicate_group(self, registry, memorial):
        requests = [
            ticket('A-100', PAV_A, 'v1', memorial, cross_reference='B-200',
                   evidence='shared paper folio 12'),
            ticket('B-200', PAV_B, 'v1', memorial, cross_reference='A-100',
                   evidence='shared paper folio 12'),
        ]
        groups = PavilionRegistry.duplicate_groups(requests)
        assert len(groups) == 1
        assert {r.request_number for r in groups[0]} == {'A-100', 'B-200'}

    def test_same_visitor_different_year_is_not_duplicate(self, memorial):
        next_year = MemorialDay.from_hebrew(5785, 12, 14)
        requests = [
            ticket('A-1', PAV_A, 'v1', memorial),
            ticket('A-2', PAV_A, 'v1', next_year),
        ]
        assert PavilionRegistry.duplicate_groups(requests) == []

    def test_cross_reference_mismatch_rejected(self, memorial):
        other = MemorialDay.from_hebrew(5785, 12, 14)
        requests = [
            ticket('A-1', PAV_A, 'v1', memorial, cross_reference='B-2'),
            ticket('B-2', PAV_B, 'v1', other),
        ]
        with pytest.raises(ValueError):
            PavilionRegistry.duplicate_groups(requests)


class TestScheduling:
    def test_maximises_confirmed_and_respects_capacity(
        self, registry, memorial
    ):
        requests = [
            ticket(f'A-{i:03d}', PAV_A, f'v{i}', memorial)
            for i in range(4)
        ]
        book = JointScheduler(registry).build(requests)
        # Pavilion A windows hold 2 + 1 = 3.
        assert book.confirmed_count == 3
        assert len(book.pending) == 1
        assert book.pending[0].reason == 'capacity'
        usage = book.window_usage()
        assert usage['wa-1'] == (2, 2)
        assert usage['wa-2'] == (1, 1)

    def test_one_booking_per_visitor_per_year(self, registry, memorial):
        requests = [
            ticket('A-100', PAV_A, 'v1', memorial, cross_reference='B-200'),
            ticket('B-200', PAV_B, 'v1', memorial, cross_reference='A-100'),
            ticket('A-101', PAV_A, 'v2', memorial),
        ]
        book = JointScheduler(registry).build(requests)
        assert book.confirmed_count == 2
        confirmed_numbers = {a.request_number for a in book.assignments}
        assert len(confirmed_numbers & {'A-100', 'B-200'}) == 1
        duplicate_pending = next(
            item for item in book.pending
            if item.request_number in {'A-100', 'B-200'}
        )
        assert duplicate_pending.reason == 'duplicate'
        assert set(duplicate_pending.related_request_numbers) == {
            'A-100', 'B-200'
        }
        group = book.duplicate_evidence()[0]
        assert group['visitor_id'] == 'v1'
        assert group['request_numbers'] == ('A-100', 'B-200')

    def test_priority_then_request_number_tie_break(
        self, memorial, boundaries
    ):
        # One window, one slot: highest priority ticket wins.
        permits = [
            make_permit(
                'p1', PAV_A, date(2024, 3, 25), 'w1',
                utc(2024, 3, 25, 8), utc(2024, 3, 25, 10), 1, boundaries,
            )
        ]
        registry = PavilionRegistry(boundaries, permits, ())
        requests = [
            ticket('A-300', PAV_A, 'v3', memorial, priority=10),
            ticket('A-100', PAV_A, 'v1', memorial, priority=1),
            ticket('A-200', PAV_A, 'v2', memorial, priority=1),
        ]
        book = JointScheduler(registry).build(requests)
        assert book.confirmed_count == 1
        winner = book.assignments[0]
        assert winner.request_number == 'A-100'
        reasons = {p.request_number: p.reason for p in book.pending}
        assert reasons == {'A-200': 'capacity', 'A-300': 'capacity'}

    def test_traceability_fields(self, registry, memorial):
        book = JointScheduler(registry).build(
            [ticket('A-100', PAV_A, 'v1', memorial)]
        )
        assignment = book.get_assignment('A-100')
        assert assignment.counter_day == date(2024, 3, 25)
        assert assignment.boundary_source == 'A-sunset-table-2024-03-25'
        assert assignment.hebrew_memorial == (5784, 13, 14)
        assert assignment.gregorian_memorial == memorial.gregorian.tuple()
        assert book.memorial_day('A-100').hebrew == memorial.hebrew
        assert book.boundary_source('A-100').local_date == date(2024, 3, 25)

    def test_no_eligible_window_stays_pending(self, memorial, boundaries):
        # Pavilion B has no permits in this registry.
        registry = PavilionRegistry(boundaries, (), ())
        book = JointScheduler(registry).build(
            [ticket('B-900', PAV_B, 'v9', memorial)]
        )
        assert book.confirmed_count == 0
        assert book.pending[0].reason == 'no_eligible_window'


class TestClosures:
    def _closure_registry(self, boundaries, permits):
        closure = Closure(
            'c-1',
            PAV_A,
            utc(2024, 3, 25, 0),
            utc(2024, 3, 26, 0),
            linked_request_numbers=('A-100',),
            reason='boiler maintenance',
        )
        ticket = ClosureTicket(
            'ct-1', closure, utc(2024, 3, 21), evidence='signed order 7'
        )
        return PavilionRegistry(boundaries, permits, (ticket,)), closure

    def test_closure_without_replacement_keeps_pending(self, memorial,
                                                       boundaries, permits):
        registry, closure = self._closure_registry(boundaries, permits)
        requests = [
            ticket('A-100', PAV_A, 'v1', memorial),
            ticket('A-101', PAV_A, 'v2', memorial),
        ]
        book = JointScheduler(registry).build(requests)
        pending = book.pending_reason('A-100')
        assert pending.reason == 'closed_without_replacement'
        assert 'ct-1' in pending.detail
        # The closure is scoped: the unrelated request still books the window.
        assert book.status('A-101') == 'confirmed'
        assert registry.closure_evidence(requests[0])[0][0] == 'ct-1'

    def test_closure_does_not_auto_pick_another_date(self, memorial,
                                                     boundaries, permits):
        registry, _ = self._closure_registry(boundaries, permits)
        request = ticket('A-100', PAV_A, 'v1', memorial)
        # Only replacement permits naming the request are eligible; the open
        # wa-2 window must not be silently offered.
        windows = registry.eligible_windows(request)
        assert windows == ()

    def test_replacement_permit_allows_booking(self, memorial, boundaries,
                                               permits):
        replacement = make_permit(
            'pa-rep', PAV_A, date(2024, 3, 27), 'wa-3',
            utc(2024, 3, 27, 8), utc(2024, 3, 27, 12), 1, boundaries,
            replaces=('A-100',),
        )
        registry, _ = self._closure_registry(
            boundaries, permits + (replacement,)
        )
        book = JointScheduler(registry).build(
            [ticket('A-100', PAV_A, 'v1', memorial)]
        )
        assignment = book.get_assignment('A-100')
        assert assignment is not None
        assert assignment.window_id == 'wa-3'
        assert assignment.counter_day == date(2024, 3, 27)
        assert assignment.permit_id == 'pa-rep'

    def test_unrelated_signed_date_never_read_in(self, memorial, boundaries,
                                                 permits):
        # Closure ticket links only A-100 and covers the 25th. A-101's signed
        # reservation on the 26th is untouched and remains available.
        registry, _ = self._closure_registry(boundaries, permits)
        other = ticket('A-101', PAV_A, 'v2', memorial)
        ids = {
            permit.permit_id
            for permit in registry.eligible_windows(other)
        }
        assert ids == {'pa-1', 'pa-2'}


class TestSharedQuota:
    def test_joint_window_shares_one_capacity(self, memorial, boundaries):
        # Both pavilions draw on the same physical window id with one slot.
        window = OperatingWindow(
            'shared', PAV_A, utc(2024, 3, 25, 8), utc(2024, 3, 25, 10), 1
        )
        boundary_a = next(
            row for row in boundaries
            if row.pavilion_id == PAV_A and row.local_date == date(2024, 3, 25)
        )
        permits = [
            Permit('p-a', PAV_A, date(2024, 3, 25), window, boundary_a),
        ]
        registry = PavilionRegistry(boundaries, permits, ())
        requests = [
            ticket('A-1', PAV_A, 'v1', memorial, priority=2),
            ticket('A-2', PAV_A, 'v2', memorial, priority=1),
        ]
        book = JointScheduler(registry).build(requests)
        assert book.confirmed_count == 1
        assert book.assignments[0].request_number == 'A-2'
        assert book.window_usage() == {'shared': (1, 1)}


class TestValidation:
    def test_utc_normalisation_and_guards(self):
        naive = datetime(2024, 3, 25, 8)
        with pytest.raises(ValueError):
            OperatingWindow(
                'w', PAV_A, naive, utc(2024, 3, 25, 9), 1
            )
        with pytest.raises(TypeError):
            BoundaryTransition(PAV_A, 'not a datetime', date(2024, 3, 25))
        with pytest.raises(TypeError):
            BoundaryTransition(PAV_A, utc(2024, 3, 24, 17), '2024-03-25')
        with pytest.raises(ValueError):
            OperatingWindow(
                'w', PAV_A, utc(2024, 3, 25, 9), utc(2024, 3, 25, 9), 1
            )
        with pytest.raises(ValueError):
            OperatingWindow(
                'w', PAV_A, utc(2024, 3, 25, 8), utc(2024, 3, 25, 9), -1
            )
        with pytest.raises(ValueError):
            Closure(
                'c', PAV_A, utc(2024, 3, 25, 9), utc(2024, 3, 25, 9)
            )

    def test_permit_pavilion_guards(self, boundaries, permits):
        window = OperatingWindow(
            'w', PAV_B, utc(2024, 3, 25, 9), utc(2024, 3, 25, 10), 1
        )
        boundary = next(
            row for row in boundaries
            if row.pavilion_id == PAV_A and row.local_date == date(2024, 3, 25)
        )
        with pytest.raises(ValueError):
            Permit('p', PAV_A, date(2024, 3, 25), window, boundary)
        other_boundary = BoundaryTransition(
            PAV_B, utc(2024, 3, 24, 18), date(2024, 3, 25)
        )
        with pytest.raises(ValueError):
            Permit('p', PAV_A, date(2024, 3, 25),
                   permits[0].window, other_boundary)

    def test_registry_accessors_and_unregistered_boundary(self, memorial,
                                                           boundaries):
        registry = PavilionRegistry(boundaries, (), ())
        assert registry.pavilion_ids == (PAV_A, PAV_B)
        assert registry.boundaries(PAV_A)
        assert registry.permits == ()
        assert registry.closure_tickets == ()
        # No boundary rows: fall back to the UTC calendar date.
        empty = PavilionRegistry((), (), ())
        assert empty.counter_day(
            PAV_A, utc(2024, 3, 25, 23)
        ) == date(2024, 3, 25)
        assert empty.boundary_source(PAV_A, utc(2024, 3, 25)) is None
        assert registry.eligible_windows(
            ticket('A-1', PAV_A, 'v1', memorial)
        ) == ()

    def test_conflicting_capacity_rejected(self, memorial, boundaries):
        day = date(2024, 3, 25)
        boundary = next(
            row for row in boundaries
            if row.pavilion_id == PAV_A and row.local_date == day
        )
        windows = [
            Permit(
                'p1', PAV_A, day,
                OperatingWindow('shared', PAV_A, utc(2024, 3, 25, 8),
                                utc(2024, 3, 25, 10), 1),
                boundary,
            ),
            Permit(
                'p2', PAV_A, day,
                OperatingWindow('shared', PAV_A, utc(2024, 3, 25, 8),
                                utc(2024, 3, 25, 10), 2),
                boundary,
            ),
        ]
        registry = PavilionRegistry(boundaries, windows, ())
        scheduler = JointScheduler(registry)
        with pytest.raises(ValueError):
            scheduler.build([ticket('A-1', PAV_A, 'v1', memorial)])

    def test_scheduler_guards(self, registry, memorial):
        with pytest.raises(TypeError):
            JointScheduler('not a registry')
        scheduler = JointScheduler(registry)
        assert scheduler.history == {}
        with pytest.raises(TypeError):
            scheduler.build_version('not a version')
        with pytest.raises(ValueError):
            scheduler.build([
                ticket('A-1', PAV_A, 'v1', memorial),
                ticket('A-1', PAV_A, 'v2', memorial),
            ])

    def test_window_contains_and_memorial_key(self, memorial, boundaries):
        permit_window = OperatingWindow(
            'w', PAV_A, utc(2024, 3, 25, 8), utc(2024, 3, 25, 16), 2
        )
        assert permit_window.contains(utc(2024, 3, 25, 15, 59))
        assert not permit_window.contains(utc(2024, 3, 25, 16))
        moved = permit_window.with_interval(
            utc(2024, 3, 26, 8), utc(2024, 3, 26, 16)
        )
        assert moved.window_id == 'w' and moved.capacity == 2
        assert memorial.key == (5784, 13, 14)

    def test_permit_without_boundary_and_pre_first_row(self, memorial,
                                                       boundaries):
        # A permit without a boundary row is accepted; counter day then falls
        # back to the UTC calendar date, including instants before the rows.
        window = OperatingWindow(
            'w', PAV_A, utc(2024, 3, 25, 8), utc(2024, 3, 25, 10), 1
        )
        registry = PavilionRegistry(
            (),
            [Permit('p', PAV_A, date(2024, 3, 25), window)],
            (),
        )
        assert registry.boundary_source(PAV_A, utc(2024, 3, 25, 9)) is None
        assert registry.counter_day(
            PAV_A, utc(2024, 3, 25, 9)
        ) == date(2024, 3, 25)
        # Instants earlier than the first registered sunset row likewise fall
        # back to the UTC calendar date.
        populated = PavilionRegistry(boundaries, (), ())
        assert populated.boundary_source(PAV_A, utc(2024, 3, 18, 12)) is None
        assert populated.counter_day(
            PAV_A, utc(2024, 3, 18, 12)
        ) == date(2024, 3, 18)

    def test_unregistered_boundary_reference_rejected(self, boundaries):
        stray = BoundaryTransition(
            PAV_A, utc(2024, 3, 24, 17), date(2024, 3, 25),
            source='stray-table',
        )
        window = OperatingWindow(
            'w', PAV_A, utc(2024, 3, 25, 8), utc(2024, 3, 25, 10), 1
        )
        with pytest.raises(ValueError):
            PavilionRegistry(
                boundaries,
                [Permit('p', PAV_A, date(2024, 3, 25), window, stray)],
                (),
            )

    def test_duplicate_group_lost_to_capacity(self, memorial, boundaries):
        # One slot total; a higher-priority different commemoration takes it,
        # so neither member of the duplicate group is served and their pending
        # reason is capacity (the group lost contention), not duplicate.
        boundary = next(
            row for row in boundaries
            if row.pavilion_id == PAV_A and row.local_date == date(2024, 3, 25)
        )
        permit = Permit(
            'p', PAV_A, date(2024, 3, 25),
            OperatingWindow('w', PAV_A, utc(2024, 3, 25, 8),
                            utc(2024, 3, 25, 10), 1),
            boundary,
        )
        registry = PavilionRegistry(boundaries, [permit], ())
        requests = [
            ticket('A-1', PAV_A, 'v1', memorial, priority=2),
            ticket('A-2', PAV_A, 'v1', memorial, priority=3),
            ticket('A-3', PAV_A, 'v2', memorial, priority=1),
        ]
        book = JointScheduler(registry).build(requests)
        assert book.confirmed_count == 1
        assert book.get_assignment('A-3') is not None
        assert book.counter_day('A-3') == date(2024, 3, 25)
        assert book.pending_reason('A-3') is None
        for number in ('A-1', 'A-2'):
            assert book.pending_reason(number).reason == 'capacity'
            assert book.pending_reason(number).related_request_numbers
        assert book.pending_reason('A-1').detail.startswith(
            'Duplicate commemoration group lost'
        )

    def test_replacement_window_inside_closure_rejected(self, memorial,
                                                        boundaries, permits):
        closure = Closure(
            'c-1', PAV_A, utc(2024, 3, 25), utc(2024, 3, 26),
            linked_request_numbers=('A-100',),
        )
        # The replacement window itself intersects the linked closure segment.
        invalid_replacement = make_permit(
            'pa-bad-rep', PAV_A, date(2024, 3, 25), 'wa-bad',
            utc(2024, 3, 25, 10), utc(2024, 3, 25, 14), 1, boundaries,
            replaces=('A-100',),
        )
        registry = PavilionRegistry(
            boundaries,
            permits + (invalid_replacement,),
            [ClosureTicket('ct-1', closure, utc(2024, 3, 22))],
        )
        request = ticket('A-100', PAV_A, 'v1', memorial)
        assert registry.eligible_windows(request) == ()
        book = JointScheduler(registry).build([request])
        assert book.confirmed_count == 0
        assert book.pending_reason('A-100').reason == (
            'closed_without_replacement'
        )

    def test_greedy_recovers_from_first_window_choice(self, memorial,
                                                      boundaries):
        # Shared window S (one pooled slot, both pavilions) and A-only ZA.
        # The priority ticket tries S first (lexicographic), but that strands
        # the B ticket which has no alternative; it must roll back to ZA.
        day = date(2024, 3, 25)
        boundary_a = next(
            row for row in boundaries
            if row.pavilion_id == PAV_A and row.local_date == day
        )
        boundary_b = next(
            row for row in boundaries
            if row.pavilion_id == PAV_B and row.local_date == day
        )
        permits = [
            Permit(
                'p-sa', PAV_A, day,
                OperatingWindow('S', PAV_A, utc(2024, 3, 25, 8),
                                utc(2024, 3, 25, 10), 1), boundary_a,
            ),
            Permit(
                'p-sb', PAV_B, day,
                OperatingWindow('S', PAV_B, utc(2024, 3, 25, 8),
                                utc(2024, 3, 25, 10), 1), boundary_b,
            ),
            Permit(
                'p-za', PAV_A, day,
                OperatingWindow('ZA', PAV_A, utc(2024, 3, 25, 11),
                                utc(2024, 3, 25, 13), 2), boundary_a,
            ),
        ]
        registry = PavilionRegistry(boundaries, permits, ())
        requests = [
            ticket('A-1', PAV_A, 'v1', memorial, priority=1),
            ticket('B-2', PAV_B, 'v2', memorial, priority=2),
        ]
        book = JointScheduler(registry).build(requests)
        assert book.confirmed_count == 2
        chosen = {a.request_number: a.window_id for a in book.assignments}
        assert chosen == {'A-1': 'ZA', 'B-2': 'S'}
        assert book.window_usage() == {'S': (1, 1), 'ZA': (1, 2)}


class TestLedgerVersions:
    def test_reopen_historical_book(self, registry, memorial):
        scheduler = JointScheduler(registry)
        first = scheduler.build(
            [ticket('A-1', PAV_A, 'v1', memorial)], version_id='v1'
        )
        assert scheduler.reopen('v1') is first
        with pytest.raises(KeyError):
            scheduler.reopen('missing')

    def test_amend_version_with_scoped_closure_ticket(self, registry, memorial,
                                                      boundaries, permits):
        version_one = LedgerVersion(
            'v1',
            utc(2024, 3, 1),
            requests=[ticket('A-100', PAV_A, 'v1', memorial)],
            permits=permits,
            boundaries=boundaries,
        )
        closure = Closure(
            'c-1', PAV_A,
            utc(2024, 3, 25), utc(2024, 3, 26),
            linked_request_numbers=('A-100',),
        )
        version_two = version_one.amend(
            'v2',
            utc(2024, 3, 22),
            closure_tickets=[ClosureTicket('ct-1', closure, utc(2024, 3, 22))],
            note='closure amendment, unrelated dates untouched',
        )
        assert version_two.parent_version == 'v1'
        assert version_two.requests == version_one.requests
        scheduler = JointScheduler(registry)
        book_one = scheduler.build_version(version_one)
        book_two = scheduler.build_version(version_two)
        assert book_one.status('A-100') == 'confirmed'
        assert book_two.status('A-100') == 'pending'
        assert (
            book_two.pending_reason('A-100').reason
            == 'closed_without_replacement'
        )
        assert scheduler.reopen('v1').confirmed_count == 1
        assert scheduler.reopen('v2').confirmed_count == 0
