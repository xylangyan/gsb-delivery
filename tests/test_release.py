# ruff: noqa: S101 # Asserts are ok in tests

import pytest

from edtf import parse_edtf
from edtf.release import (
    AddSuspension,
    Declaration,
    INVALID_DATE,
    IncompleteBatchError,
    RemoveDeclaration,
    ReplaceDeclaration,
    ReleaseLedger,
    Suspension,
    civil_from_ordinal,
    declaration_spans,
    is_leap_year,
    ordinal,
    valid_ymd,
)


def make_ledger():
    return ReleaseLedger(
        [
            Declaration("甲", "200X-02-29", 0),
            Declaration("甲", "200X-02-29", 1),
            Declaration("乙", "[2000-02-29,2004-02-28,2008-02-29]"),
        ]
    )


def apply_amendment(ledger):
    batch = ledger.begin_batch("amendment", 1)
    ledger.add_slip(
        "amendment",
        [
            RemoveDeclaration(institution="甲", edtf="200X-02-29", occurrence=0),
            ReplaceDeclaration(
                Declaration("乙", "2004-02-28"),
                Declaration("乙", "2004-02-29"),
            ),
            AddSuspension(Suspension(2, 29, 2000, 2000)),
        ],
    )
    assert batch.complete
    return ledger.complete_batch("amendment", "v2")


def test_original_version_releases_two_leap_days():
    ledger = make_ledger()
    window = ledger.active.query(2000, 2009)

    assert window.count() == 2
    assert [str(day) for day in window.days()] == ["2000-02-29", "2008-02-29"]
    assert window.nth(1).isoformat() == "2000-02-29"
    assert window.nth(2).isoformat() == "2008-02-29"


def test_duplicates_from_one_institution_count_once():
    ledger = make_ledger()
    window = ledger.active.query(2000, 2009)
    explanation = window.explain((2000, 2, 29))

    assert explanation.institutions == ("乙", "甲")
    assert [approval.position for approval in explanation.approvals] == [0, 1, None]
    assert [str(approval.declaration) for approval in explanation.approvals] == [
        "甲: 200X-02-29",
        "甲: 200X-02-29",
        "乙: [2000-02-29,2004-02-28,2008-02-29]",
    ]
    # 2004-02-28 is only in 乙's list, so 甲+乙 do not approve it.
    assert window.explain((2004, 2, 28)).reason == "insufficient_institutions"


def test_amendment_replaces_member_and_suspends_hardcoded_leap_day():
    ledger = make_ledger()
    version = apply_amendment(ledger)

    assert [str(declaration) for declaration in version.declarations] == [
        "甲: 200X-02-29",
        "乙: [2000-02-29,2004-02-29,2008-02-29]",
    ]

    window = version.query(2000, 2009)
    assert window.count() == 2
    assert window.nth(1).isoformat() == "2004-02-29"
    assert window.nth(2).isoformat() == "2008-02-29"

    suspended = window.explain((2000, 2, 29))
    assert suspended.reason == "suspended"
    assert suspended.approvals
    assert suspended.institutions == ("乙", "甲")
    assert suspended.suspensions == (Suspension(2, 29, 2000, 2000),)

    approved = window.explain((2004, 2, 29))
    assert approved.reason == "eligible"
    assert [str(approval.declaration) for approval in approved.approvals] == [
        "甲: 200X-02-29",
        "乙: [2000-02-29,2004-02-29,2008-02-29]",
    ]
    assert approved.institutions == ("乙", "甲")
    assert window.explain((2004, 2, 28)).reason == "insufficient_institutions"


def test_previous_version_keeps_its_first_day():
    ledger = make_ledger()
    apply_amendment(ledger)

    assert ledger.version("v1").query(2000, 2009).nth(1).isoformat() == "2000-02-29"
    assert ledger.version("v2").query(2000, 2009).nth(1).isoformat() == "2004-02-29"
    # The untouched 甲 declaration is retained in both versions.
    assert ledger.version("v1").query(2004, 2009).explain((2008, 2, 29)).eligible
    assert ledger.version("v2").query(2004, 2009).explain((2008, 2, 29)).eligible


def test_incomplete_batch_does_not_change_the_version():
    ledger = make_ledger()
    batch = ledger.begin_batch("amendment", 2)
    ledger.add_slip(
        "amendment",
        RemoveDeclaration(institution="甲", edtf="200X-02-29", occurrence=0),
    )

    assert ledger.pending_slips("amendment") == 1
    with pytest.raises(IncompleteBatchError):
        ledger.complete_batch("amendment", "v2")
    assert ledger.active.label == "v1"
    assert ledger.active.query(2000, 2009).nth(1).isoformat() == "2000-02-29"

    ledger.add_slip("amendment", AddSuspension(Suspension(2, 29, 2000, 2000)))
    version = ledger.complete_batch("amendment", "v2")
    assert version.label == "v2"
    assert version.query(2000, 2009).count() == 1


def test_one_slip_may_contain_several_operations():
    ledger = make_ledger()
    batch = ledger.begin_batch("amendment", 1)
    ledger.add_slip(
        "amendment",
        [
            RemoveDeclaration(institution="甲", edtf="200X-02-29", occurrence=0),
            AddSuspension(Suspension(2, 29, 2000, 2000)),
        ],
    )
    assert batch.complete
    version = ledger.complete_batch("amendment", "v2")
    # 甲 still has one 200X-02-29 declaration and 乙's list still covers 2000
    # and 2008, so both days have two institutions; 2000 is suspended.
    window = version.query(2000, 2009)
    assert [str(day) for day in window] == ["2008-02-29"]
    assert window.explain((2000, 2, 29)).reason == "suspended"
    assert window.explain((2008, 2, 29)).reason == "eligible"


def test_recurring_suspension_respects_leap_year_rules():
    ledger = ReleaseLedger(
        [Declaration("甲", "1900/2100"), Declaration("乙", "1900/2100")],
        suspensions=[Suspension(2, 29, 1900, 2100)],
    )
    window = ledger.active.query(1900, 2100)

    assert window.explain((1900, 2, 29)).reason == INVALID_DATE
    assert window.explain((2100, 2, 29)).reason == INVALID_DATE
    assert window.explain((2000, 2, 29)).reason == "suspended"
    assert window.explain((2004, 2, 29)).reason == "suspended"

    # 1900-01-01 .. 2100-12-31 minus the 49 real 29 Februaries in that span.
    total = ordinal(2100, 12, 31) - ordinal(1900, 1, 1) + 1
    assert window.count() == total - 49
    assert window.first().isoformat() == "1900-01-01"
    assert window.last().isoformat() == "2100-12-31"


def test_suspension_does_not_apply_outside_its_year_range():
    ledger = ReleaseLedger(
        [Declaration("甲", "Y2004"), Declaration("乙", "Y2012")],
        suspensions=[Suspension(2, 29, 2000, 2008)],
    )
    window = ledger.active.query(2004, 2012)

    assert window.explain((2004, 2, 29)).reason == "suspended"
    assert window.explain((2008, 2, 29)).reason == "suspended"
    # 2012 is outside the suspension range, so it is released if approved by
    # both institutions; it is not in this ledger, so it is not approved.
    assert window.explain((2012, 2, 29)).reason == "insufficient_institutions"


def test_large_year_range_is_counted_without_enumerating_days():
    # The library does not parse Y-prefixed intervals, so the declaration uses
    # a bounded four-digit decade while the business query uses huge Y years.
    ledger = ReleaseLedger(
        [Declaration("甲", "2000/2009"), Declaration("乙", "Y10000")]
    )
    # Y10000 alone cannot approve the decade.
    assert ledger.active.query(2000, 2009).count() == 0

    ledger = ReleaseLedger(
        [Declaration("甲", "2000/2009"), Declaration("乙", "2000/2009")]
    )
    window = ledger.active.query("Y-1000000", "Y1000000")

    total_days = ordinal(2009, 12, 31) - ordinal(2000, 1, 1) + 1
    assert window.count() == total_days
    assert window.nth(1).isoformat() == "2000-01-01"
    assert window.nth(total_days).isoformat() == "2009-12-31"
    # The count did not scale with the width of the queried window.
    assert window.start_year == -1000000 and window.end_year == 1000000


def test_year_zero_and_negative_date_ordinals():
    assert civil_from_ordinal(0) == (0, 1, 1)
    assert civil_from_ordinal(365) == (0, 12, 31)
    assert civil_from_ordinal(-1) == (-1, 12, 31)
    assert is_leap_year(0) and is_leap_year(-400) and not is_leap_year(-100)
    assert valid_ymd(0, 2, 29)
    assert not valid_ymd(1900, 2, 29)


def test_list_forms_are_unions_and_expand_omitted_components():
    this_year = declaration_spans(Declaration("甲", "200X-02-29"))
    assert [civil_from_ordinal(start) for start, _ in this_year] == [
        (2000, 2, 29),
        (2004, 2, 29),
        (2008, 2, 29),
    ]

    # Both list delimiters describe the union of the listed dates.
    choice = declaration_spans(Declaration("甲", "[2000-02,2004-02]"))
    inclusive = declaration_spans(Declaration("甲", "{2000-02,2004-02}"))
    assert choice == inclusive

    # A member of a list may be a consecutive range.
    ranged = declaration_spans(Declaration("甲", "[1774-11..1774-12]"))
    assert [civil_from_ordinal(start) for start, _ in ranged] == [(1774, 11, 1)]
    assert civil_from_ordinal(ranged[0][1]) == (1774, 12, 31)


def test_qualified_and_open_declarations_do_not_participate():
    assert declaration_spans(Declaration("甲", "2000-02-29?")) == []
    assert declaration_spans(Declaration("甲", "2000-02-29~")) == []
    assert declaration_spans(Declaration("甲", "../2006")) == []
    assert declaration_spans(Declaration("甲", "2004/..")) == []
    assert declaration_spans(Declaration("甲", "[..1760-12-03]")) == []
    assert declaration_spans(Declaration("甲", "2000S2")) == []


def test_declaration_expansion_does_not_change_basic_edtf_behavior():
    before = parse_edtf("2004-06-11?")
    assert before.lower_fuzzy()[:3] == (2003, 5, 10)
    assert before.upper_fuzzy()[:3] == (2005, 7, 12)
    assert parse_edtf("200X-02-29").upper_strict()[:3] == (2009, 2, 29)
    assert parse_edtf("199X").upper_strict()[:3] == (1999, 12, 31)
