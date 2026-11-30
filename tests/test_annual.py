import pytest

from pyluach import annual, inventory
from pyluach.dates import HebrewDate, Rounding


def test_adar_rules_share_common_year_then_split_in_leap_year():
    adar1 = annual.AnnualRule(
        5783, 12, 29, leap_month=annual.LeapMonth.ADAR_I, item_id='A-1'
    )
    adar2 = annual.AnnualRule(
        5783, 12, 29, leap_month=annual.LeapMonth.ADAR_II, item_id='A-2'
    )
    assert adar1.plan(5783) == adar2.plan(5783) == HebrewDate(5783, 12, 29)
    assert adar1.plan(5784) == HebrewDate(5784, 12, 29)
    assert adar2.plan(5784) == HebrewDate(5784, 13, 29)
    assert adar1.plan(5785) == adar2.plan(5785)


def test_leap_month_accepts_names_numbers_and_booleans():
    assert annual.AnnualRule(
        month='Adar I', day=29
    ).leap_month is annual.LeapMonth.ADAR_I
    assert annual.AnnualRule(
        month='Adar II', day=29
    ).leap_month is annual.LeapMonth.ADAR_II
    assert annual.AnnualRule(
        month=12, day=29, leap_month=1
    ).leap_month is annual.LeapMonth.ADAR_I
    assert annual.AnnualRule(
        month=12, day=29, leap_month=2
    ).leap_month is annual.LeapMonth.ADAR_II
    assert annual.AnnualRule(
        month=12, day=29, adar1=True
    ).leap_month is annual.LeapMonth.ADAR_I


def test_rule_written_in_leap_year_defaults_to_adar_1():
    rule = annual.AnnualRule(5784, 12, 29)
    assert rule.leap_month is annual.LeapMonth.ADAR_I
    assert rule.plan(5784) == HebrewDate(5784, 12, 29)


def test_rule_written_in_common_year_can_still_be_adar_2():
    rule = annual.AnnualRule(5783, 'Adar II', 29)
    assert rule.leap_month is annual.LeapMonth.ADAR_II
    assert rule.plan(5783) == HebrewDate(5783, 12, 29)
    assert rule.plan(5784) == HebrewDate(5784, 13, 29)


def test_rounding_choices():
    previous = annual.AnnualRule(
        5783, 12, 30, leap_month='Adar I',
        rounding=Rounding.PREVIOUS_DAY,
    )
    following = annual.AnnualRule(
        5783, 12, 30, leap_month='Adar I',
        rounding=Rounding.NEXT_DAY,
    )
    assert previous.plan(5783) == HebrewDate(5783, 12, 29)
    assert following.plan(5783) == HebrewDate(5783, 1, 1)
    with pytest.raises(ValueError):
        annual.AnnualRule(
            5783, 12, 30, leap_month='Adar I',
            rounding=Rounding.EXCEPTION,
        ).plan(5783)


def test_rounding_strings():
    assert annual.AnnualRule(
        month=12, day=30, leap_month='Adar I', rounding='back'
    ).rounding is Rounding.PREVIOUS_DAY
    assert annual.AnnualRule(
        month=12, day=30, leap_month='Adar I', rounding='next'
    ).rounding is Rounding.NEXT_DAY
    with pytest.raises(ValueError):
        annual.AnnualRule(month=12, day=30, rounding='sideways')


def test_forward_rounding_still_belongs_to_original_rule_year():
    rule = annual.AnnualRule(
        5783, 12, 30, leap_month='Adar I', rounding=Rounding.NEXT_DAY,
        item_id='B-1',
    )
    planned = rule.plan(5783)
    assert planned == HebrewDate(5783, 1, 1)
    assert planned.year == 5783
    assert rule.rule_year_for(planned.to_greg()) == 5783
    occurrence = annual.resolve_occurrences(planned, [rule])[0]
    assert occurrence.rule_year == 5783
    assert occurrence.planned == planned


def test_previous_rounding_stays_in_month():
    rule = annual.AnnualRule(
        5783, 12, 30, leap_month='Adar I',
        rounding=Rounding.PREVIOUS_DAY,
    )
    assert rule.plan(5783) == HebrewDate(5783, 12, 29)


def test_schedule_actual_does_not_change_rule_or_next_year():
    adar1 = annual.AnnualRule(5783, 12, 29, leap_month='Adar I')
    adar2 = annual.AnnualRule(5783, 12, 29, leap_month='Adar II')
    schedule = annual.AnnualSchedule([adar1, adar2])

    first_issue = schedule.issue(5783)
    assert [occ.actual for occ in first_issue] == [
        HebrewDate(5783, 12, 29),
        HebrewDate(5783, 12, 29),
    ]

    changed = first_issue[0].actual + 1
    schedule.set_actual(adar1, 5783, changed)
    assert schedule.occurrence(5783, adar1).actual == changed
    assert schedule.occurrence(5783, adar1).planned == HebrewDate(
        5783, 12, 29
    )
    assert adar1.day == 29
    assert adar1.month == 12

    # The already-issued list reflects the temporary actual date, but
    # its planned date is unchanged.
    assert [occ.actual for occ in schedule.issued()] == [
        changed,
        HebrewDate(5783, 12, 29),
    ]
    assert [occ.planned for occ in schedule.issued()] == [
        HebrewDate(5783, 12, 29),
        HebrewDate(5783, 12, 29),
    ]

    next_year = schedule.advance(5783)
    assert [occ.actual for occ in next_year] == [
        HebrewDate(5784, 12, 29),
        HebrewDate(5784, 13, 29),
    ]
    assert [
        occ.rule_year for occ in next_year
    ] == [5784, 5784]
    assert [occ.item_id for occ in schedule.issue(5783)] == [None, None]


def test_issued_schedule_can_advance_without_explicit_year():
    rule = annual.AnnualRule(5783, 12, 29, leap_month='Adar I')
    schedule = annual.AnnualSchedule(rule)
    schedule.issue(5783)
    next_year = schedule.next_year()
    assert next_year[0].rule_year == 5784
    assert schedule.issued() is not None


def test_carry_forward_from_issued_gregorian_pairs():
    adar1 = annual.AnnualRule(5783, 12, 29, leap_month='Adar I', item_id='A')
    adar2 = annual.AnnualRule(5783, 12, 29, leap_month='Adar II', item_id='B')
    schedule = annual.AnnualSchedule([adar1, adar2])
    schedule.set_actual('A', 5783, HebrewDate(5783, 12, 28))
    issued = [
        (HebrewDate(5783, 12, 29).to_greg(), 'A'),
        (HebrewDate(5783, 12, 29).to_greg(), 'B'),
    ]
    next_year = schedule.advance_from_issued(issued)
    assert [(occ.item_id, occ.planned) for occ in next_year] == [
        ('A', HebrewDate(5784, 12, 29)),
        ('B', HebrewDate(5784, 13, 29)),
    ]
    assert [occ.overridden for occ in next_year] == [False, False]


def test_carry_forward_from_shifted_or_item_only_records():
    adar1 = annual.AnnualRule(5783, 12, 29, leap_month='Adar I', item_id='A')
    adar2 = annual.AnnualRule(5783, 12, 29, leap_month='Adar II', item_id='B')
    schedule = annual.AnnualSchedule([adar1, adar2])
    shifted = HebrewDate(5783, 12, 29).to_greg() + 1
    next_year = schedule.advance_from_issued(
        [(shifted, 'A'), (HebrewDate(5783, 12, 29).to_greg(), 'B')]
    )
    assert [(occ.item_id, occ.planned) for occ in next_year] == [
        ('A', HebrewDate(5784, 12, 29)),
        ('B', HebrewDate(5784, 13, 29)),
    ]
    item_only = schedule.advance_from_issued([{'item_id': 'B', 'year': 5783}])
    assert [(occ.item_id, occ.planned) for occ in item_only] == [
        ('B', HebrewDate(5784, 13, 29)),
    ]


def test_numeric_item_ids_are_not_confused_with_rule_indexes():
    first = annual.AnnualRule(
        5783, 12, 29, leap_month='Adar I', item_id=1
    )
    second = annual.AnnualRule(
        5783, 12, 29, leap_month='Adar II', item_id=0
    )
    schedule = annual.AnnualSchedule([first, second])
    assert schedule.rule_for_item(1) is first
    assert schedule.occurrence(5783, rule=1).rule is first
    assert schedule.occurrence(5783, rule=0).rule is second


def test_carry_forward_rejects_ambiguous_unidentified_record():
    adar1 = annual.AnnualRule(5783, 12, 29, leap_month='Adar I')
    adar2 = annual.AnnualRule(5783, 12, 29, leap_month='Adar II')
    schedule = annual.AnnualSchedule([adar1, adar2])
    with pytest.raises(ValueError):
        schedule.advance_from_issued([HebrewDate(5783, 12, 29).to_greg()])
    with pytest.raises(ValueError):
        schedule.advance_from_issued([])


def test_actual_override_from_mapping():
    rule = annual.AnnualRule(5783, 12, 29, leap_month='Adar I')
    schedule = annual.AnnualSchedule(
        [rule],
        overrides={5783: HebrewDate(5783, 12, 28)},
    )
    assert schedule.occurrence(5783, rule).planned == HebrewDate(
        5783, 12, 29
    )
    assert schedule.occurrence(5783, rule).actual == HebrewDate(5783, 12, 28)


def test_old_slip_lists_both_candidates_then_confirms_one():
    adar1 = annual.AnnualRule(5783, 12, 29, leap_month='Adar I')
    adar2 = annual.AnnualRule(5783, 12, 29, leap_month='Adar II')
    schedule = annual.AnnualSchedule([adar1, adar2])

    old_slip = HebrewDate(5783, 12, 29).to_greg()
    candidates = schedule.resolve(old_slip)
    assert len(candidates) == 2
    assert {occ.rule for occ in candidates} == {adar1, adar2}

    confirmed = schedule.confirm(
        candidates,
        HebrewDate(5784, 12, 29),
    )
    assert confirmed is not None
    assert confirmed.rule is adar1

    with pytest.raises(annual.AmbiguousRuleError):
        schedule.confirm(
            candidates,
            HebrewDate(5784, 1, 1),
            strict=True,
        )


def test_old_slip_actual_override_is_considered():
    adar1 = annual.AnnualRule(5783, 12, 29, leap_month='Adar I')
    adar2 = annual.AnnualRule(5783, 12, 29, leap_month='Adar II')
    schedule = annual.AnnualSchedule([adar1, adar2])
    actual = HebrewDate(5783, 12, 29) + 1
    schedule.set_actual(adar1, 5783, actual)

    candidates = schedule.resolve(actual.to_greg())
    assert [occ.rule for occ in candidates] == [adar1]
    assert candidates[0].actual == actual
    assert candidates[0].planned == HebrewDate(5783, 12, 29)


def test_report_exposes_planned_actual_and_rule():
    rule = annual.AnnualRule(
        5783, 12, 29, leap_month='Adar II', item_id='A-2'
    )
    schedule = annual.AnnualSchedule(
        [rule], overrides={5783: HebrewDate(5783, 12, 28)}
    )
    report = schedule.report(5783)[0]
    assert report['item_id'] == 'A-2'
    assert report['rule_year'] == 5783
    assert report['planned'] == (5783, 12, 29)
    assert report['actual'] == (5783, 12, 28)
    assert report['overridden'] is True
    assert report['rule']['leap_month'] == 'ADAR_II'


def test_occurrence_properties_and_aliases():
    rule = annual.AnnualRule(
        5783, 12, 29, leap_month='Adar I', item_id='A-1'
    )
    occurrence = rule.occurrence(5784)
    assert occurrence.planned_date == occurrence.planned
    assert occurrence.actual_date == occurrence.actual
    assert occurrence.actual_greg == occurrence.actual.to_greg()
    assert occurrence.overridden is False
    assert occurrence.is_overridden is False
    assert occurrence.item_id == 'A-1'
    assert occurrence.year == 5784


def test_schedule_occurrence_by_item_id():
    rule = annual.AnnualRule(
        5783, 12, 29, leap_month='Adar I', item_id='A-1'
    )
    schedule = annual.AnnualSchedule([rule])
    assert schedule.occurrence(5783, item_id='A-1') == schedule.occurrence(
        5783, rule
    )
    assert schedule.rule_for_item('A-1') is rule


def test_rule_serialisation_round_trip():
    rule = annual.AnnualRule(
        5783, 12, 30, leap_month='Adar I',
        rounding=Rounding.PREVIOUS_DAY, item_id=17,
    )
    restored = annual.AnnualRule.from_dict(rule.to_dict())
    assert restored == rule
    assert restored.plan(5783) == rule.plan(5783)


def test_result_is_greppable_from_occurrence():
    rule = annual.AnnualRule(
        5783, 12, 29, leap_month='Adar I', item_id='A-1'
    )
    occurrence = rule.occurrence(5784)
    assert occurrence.month == 12
    assert occurrence.day == 29
    assert occurrence.leap_month is annual.LeapMonth.ADAR_I
    assert occurrence.rounding is Rounding.NEXT_DAY
    assert occurrence.direction is Rounding.NEXT_DAY
    assert occurrence.rule_date == HebrewDate(5783, 12, 29)


def test_rule_repr_round_trip():
    rule = annual.AnnualRule(
        5783, 12, 29, leap_month='Adar II',
        rounding=Rounding.PREVIOUS_DAY, item_id='A',
    )
    assert eval(repr(rule), vars(annual)) == rule


def test_schedule_repr():
    rule = annual.AnnualRule(5783, 12, 29, leap_month='Adar I')
    schedule = annual.AnnualSchedule([rule])
    assert eval(repr(schedule), vars(annual)) == schedule


def test_unknown_year_rule_can_still_plan():
    rule = annual.AnnualRule('Adar I', 29)
    assert rule.year is None
    assert rule.plan(5784) == HebrewDate(5784, 12, 29)
    assert rule.plan(5783) == HebrewDate(5783, 12, 29)


def test_rule_from_date_objects():
    source = HebrewDate(5784, 13, 29)
    rule = annual.AnnualRule.from_date(source, item_id='X')
    assert (rule.year, rule.month, rule.day) == (5784, 13, 29)
    assert rule.leap_month is annual.LeapMonth.ADAR_II

    greg = source.to_greg()
    rule2 = annual.AnnualRule.from_gregorian(greg)
    assert (rule2.year, rule2.month, rule2.day) == (5784, 13, 29)


def test_rule_replace():
    rule = annual.AnnualRule(
        5783, 12, 29, leap_month='Adar I', item_id='A'
    )
    changed = rule.replace(leap_month='Adar II')
    assert changed.leap_month is annual.LeapMonth.ADAR_II
    assert rule.leap_month is annual.LeapMonth.ADAR_I
    assert changed.item_id == 'A'


def test_resolution_helpers():
    adar1 = annual.AnnualRule(5783, 12, 29, leap_month='Adar I')
    adar2 = annual.AnnualRule(5783, 12, 29, leap_month='Adar II')
    value = HebrewDate(5783, 12, 29)
    assert annual.rules_for_date(value, [adar1, adar2]) == [adar1, adar2]
    assert len(annual.occurrences_on(value, [adar1, adar2])) == 2
    assert len(annual.find_occurrences(value, [adar1, adar2])) == 2


def test_resolution_year_filter():
    rule = annual.AnnualRule(5783, 12, 29, leap_month='Adar I')
    value = HebrewDate(5784, 12, 29)
    assert len(annual.resolve_occurrences(value, [rule])) == 1
    assert annual.resolve_occurrences(value, [rule], year=5784)


def test_resolution_actual_only_and_planned_only():
    rule = annual.AnnualRule(5783, 12, 29, leap_month='Adar I')
    schedule = annual.AnnualSchedule(
        [rule], overrides={5783: HebrewDate(5783, 12, 28)}
    )
    planned = HebrewDate(5783, 12, 29)
    actual = HebrewDate(5783, 12, 28)
    assert schedule.resolve(planned, actual=True) == []
    assert len(schedule.resolve(planned, actual=False)) == 1
    assert schedule.resolve(actual, actual=True)
    assert schedule.resolve(actual, actual=False) == []


def test_clear_actual_restores_plan():
    rule = annual.AnnualRule(5783, 12, 29, leap_month='Adar I')
    schedule = annual.AnnualSchedule([rule])
    schedule.set_actual(rule, 5783, HebrewDate(5783, 12, 28))
    assert schedule.occurrence(5783, rule).overridden is True
    schedule.clear_actual(rule, 5783)
    assert schedule.occurrence(5783, rule).overridden is False


def test_bad_inputs():
    with pytest.raises(ValueError):
        annual.AnnualRule(0, 12, 29)
    with pytest.raises(ValueError):
        annual.AnnualRule(5783, 14, 1)
    with pytest.raises(ValueError):
        annual.AnnualRule(5783, 12, 31)
    with pytest.raises(ValueError):
        annual.AnnualRule(5783, 12, 0)
    with pytest.raises(TypeError):
        annual.AnnualRule(5783, 12, '29')
    with pytest.raises(ValueError):
        annual.AnnualRule(5783, 12, 29, leap_month=3)
    with pytest.raises(TypeError):
        annual.AnnualRule(5783, 12, 29, rounding=[])


def test_schedule_index_and_item_errors():
    rule = annual.AnnualRule(5783, 12, 29, item_id='A')
    schedule = annual.AnnualSchedule([rule])
    assert schedule.occurrence(5783, index=0).rule is rule
    with pytest.raises(KeyError):
        schedule.rule_for_item('missing')
    with pytest.raises(ValueError):
        annual.AnnualSchedule([rule, rule]).set_actual(
            5783, HebrewDate(5783, 12, 28)
        )


def test_direct_date_arithmetic_is_unchanged():
    date = HebrewDate(5783, 12, 29)
    assert date + 1 == HebrewDate(5783, 1, 1)
    assert date.add(years=1) == HebrewDate(5784, 13, 29)
    assert date.add(years=1, adar1=True) == HebrewDate(5784, 12, 29)
    assert date.add(years=1, adar1=False) == HebrewDate(5784, 13, 29)
    assert date.subtract(years=1) == HebrewDate(5782, 13, 29)
    assert date.subtract(years=1, adar1=True) == HebrewDate(5782, 12, 29)


def test_inventory_module_aliases():
    rule = inventory.InventoryRule(
        5783, 12, 29, leap_month='Adar II', item_id='A'
    )
    assert isinstance(rule, annual.AnnualRule)
    schedule = inventory.InventorySchedule([rule])
    assert schedule.occurrence(5784).planned == HebrewDate(5784, 13, 29)
    assert inventory.LeapMonth.ADAR_II is annual.LeapMonth.ADAR_II
