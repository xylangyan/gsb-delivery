"""Inventory-oriented names for :mod:`pyluach.annual`.

This module is a thin alias.  An annual inventory rule is an
:class:`~pyluach.annual.AnnualRule`, and the collection of rules plus
year-specific actual dates is an
:class:`~pyluach.annual.AnnualSchedule`.
"""

from pyluach.annual import (  # noqa: F401
    ADAR_I,
    ADAR_II,
    Adar,
    AdarMonth,
    AmbiguousRuleError,
    AnnualOccurrence,
    AnnualRule,
    AnnualSchedule,
    InventoryItem,
    InventoryRule,
    InventorySchedule,
    LeapMonth,
    Occurrence,
    RecurrenceSchedule,
    RecurringRule,
    Rounding,
    Rule,
    candidates_for_date,
    confirm,
    confirm_occurrence,
    find_occurrences,
    narrow_candidates,
    occurrences_for_date,
    occurrences_on,
    resolve,
    resolve_and_confirm,
    resolve_occurrences,
    rules_for_date,
)

__all__ = [
    'LeapMonth',
    'Rounding',
    'Adar',
    'AdarMonth',
    'ADAR_I',
    'ADAR_II',
    'AnnualRule',
    'InventoryRule',
    'RecurringRule',
    'Rule',
    'Occurrence',
    'AnnualOccurrence',
    'InventoryItem',
    'AnnualSchedule',
    'InventorySchedule',
    'RecurrenceSchedule',
    'AmbiguousRuleError',
    'resolve_occurrences',
    'resolve',
    'occurrences_on',
    'occurrences_for_date',
    'find_occurrences',
    'candidates_for_date',
    'rules_for_date',
    'narrow_candidates',
    'confirm_occurrence',
    'confirm',
    'resolve_and_confirm',
]
