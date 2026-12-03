# -*- coding: utf-8 -*-
"""Regression fixtures for moving Datatest tolerance rules from
scripts to table configuration.

The fixtures in this module are intentionally data-only: the real
``validate()`` entry point generates the differences, and acceptance
objects are composed with the public ``&`` and ``|`` operators. No
rule logic is reimplemented here.

The controlled sample has two trays. The first tray produces, in
this order:

1. a small deviation that an ordinary tolerance accepts;
2. a missing item that must be rejected;
3. two duplicate differences that may be forgiven by a quota.

The second tray produces one duplicate whose literal value is
identical to a duplicate in the first tray. Each duplicate also
carries the occurrence number of the row that produced it, so tests
can identify *which* duplicate survived instead of only counting
survivors.
"""

from __future__ import absolute_import

from datatest import Deviation
from datatest import Extra
from datatest import Missing
from datatest import ValidationError
from datatest import accepted
from datatest import validate
from datatest._compatibility.collections import OrderedDict

from datatest.acceptances import AcceptedCount
from datatest.acceptances import AcceptedTolerance
from datatest.acceptances import IntersectedAcceptance


class RegisteredExtra(Extra):
    """An Extra that remembers the occurrence number of its source row.

    Two duplicates can compare equal by value while remaining distinct
    audit objects. Tests can then assert on the surviving occurrence
    number, not merely on a remaining count.
    """
    __slots__ = ('occurrence',)

    def __init__(self, value, occurrence):
        super(RegisteredExtra, self).__init__(value)
        self.occurrence = occurrence

    def __eq__(self, other):
        if self.__class__ != other.__class__:
            return False
        return self.args == other.args and self.occurrence == other.occurrence

    def __ne__(self, other):
        return not self.__eq__(other)

    def __hash__(self):
        return hash((self.__class__, self.args, self.occurrence))

    def __repr__(self):
        return 'RegisteredExtra({0!r}, occurrence={1!r})'.format(
            self.args[0], self.occurrence)


# Row identifiers used by the source data. Keeping the values in one
# dictionary makes it hard for a fixture to drift away from its
# expected difference object.
REGISTERED = OrderedDict([
    ('small-1', Deviation(+1, 100)),
    ('seal-1', Missing('seal')),
    ('dup-1', RegisteredExtra('dup', 1)),
    ('dup-2', RegisteredExtra('dup', 2)),
    ('dup-3', RegisteredExtra('dup', 3)),
    ('dup-4', RegisteredExtra('dup', 4)),
    ('dup-5', RegisteredExtra('dup', 5)),
    ('big-1', Deviation(+3, 200)),
])


# The same controlled sample using equal Extra objects. These make the
# duplicate values literally identical, so any surviving duplicate is
# indistinguishable by value. The registered sample above carries the
# occurrence number instead.
PLAIN = OrderedDict([
    ('small-1', Deviation(+1, 100)),
    ('seal-1', Missing('seal')),
    ('dup-1', Extra('dup')),
    ('dup-2', Extra('dup')),
    ('dup-3', Extra('dup')),
    ('big-1', Deviation(+3, 200)),
])


def _requirement(identifier):
    return REGISTERED[identifier]


def _plain_requirement(identifier):
    return PLAIN[identifier]


def tray_data(plain=False):
    """Return fresh source rows for the two-tray sample."""
    return OrderedDict([
        ('tray-1', ['small-1', 'seal-1', 'dup-1', 'dup-2']),
        ('tray-2', ['dup-3']),
    ])


def reversed_tray_data(plain=False):
    """Return the same sample with the second tray encountered first."""
    return OrderedDict([
        ('tray-2', ['dup-3']),
        ('tray-1', ['small-1', 'seal-1', 'dup-1', 'dup-2']),
    ])


def changed_duplicate_data(plain=False):
    """Return the sample with the second first-tray duplicate replaced.

    The replacement is a larger deviation that only the deviation
    branch can accept. This distinguishes a genuine union from a
    changed combination that lets the quota branch absorb it.
    """
    return OrderedDict([
        ('tray-1', ['small-1', 'seal-1', 'dup-1', 'big-1']),
        ('tray-2', ['dup-3']),
    ])


def single_duplicate_data(plain=False):
    """Return one duplicate in each tray."""
    return OrderedDict([
        ('tray-1', ['dup-1']),
        ('tray-2', ['dup-3']),
    ])


def single_duplicate_reversed_data(plain=False):
    """Return one duplicate in each tray, second tray first."""
    return OrderedDict([
        ('tray-2', ['dup-3']),
        ('tray-1', ['dup-1']),
    ])


def batch_data(key, occurrences, plain=False):
    """Return a one-tray batch with the given duplicate occurrences."""
    return OrderedDict([
        (key, ['dup-{0}'.format(x) for x in occurrences]),
    ])


def _get_requirement(plain):
    return _plain_requirement if plain else _requirement


def remaining_differences(acceptance, data, plain=False):
    """Run data through the real entry point and return the
    remaining differences as ``{tray: [difference, ...]}``.

    This asserts that a failed run leaves a ``ValidationError`` and
    normalizes its mapping-like shape. It deliberately does not
    compare difference counts.
    """
    try:
        with acceptance:
            validate(data, _get_requirement(plain))
    except ValidationError as err:
        differences = err.differences
        if not isinstance(differences, dict):
            differences = {None: differences}
        normalized = {}
        for key, value in differences.items():
            if isinstance(value, (list, tuple)):
                normalized[key] = list(value)
            else:
                normalized[key] = [value]
        return normalized
    return {}


def occurrence_numbers(differences, tray):
    """Return occurrence numbers of RegisteredExtra items in *tray*."""
    values = differences.get(tray, [])
    return [x.occurrence for x in values if isinstance(x, RegisteredExtra)]


def difference_classes(differences, tray):
    """Return the classes of differences left in *tray*."""
    return [x.__class__ for x in differences.get(tray, [])]


def remaining_deviation_differences(acceptance, data):
    """Run the small-deviation fixture through the real entry point."""
    try:
        with acceptance:
            validate(data, _deviation_requirement)
    except ValidationError as err:
        differences = err.differences
        if not isinstance(differences, dict):
            differences = {None: differences}
        normalized = {}
        for key, value in differences.items():
            if isinstance(value, (list, tuple)):
                normalized[key] = list(value)
            else:
                normalized[key] = [value]
        return normalized
    return {}


# --------------------------------------------------------------------
# Defective doubles. These are used ONLY by the regression tests. They
# reproduce three concrete ways a table-driven migration can go wrong.
# The frozen rule classes themselves are never modified.
# --------------------------------------------------------------------

class LeakyGroupCount(AcceptedCount):
    """Double for a group-scoped quota that is treated as one
    whole-run quota: the allowance is initialized lazily and then
    carries across tray boundaries.
    """
    def start_group(self, key):
        if self._scope == 'group' and self._count is None:
            self._limit = self.number
            self._count = 0


class EagerIntersection(IntersectedAcceptance):
    """Double for an intersection that checks the quota before the
    inert ordinary condition.

    The shipped class orders element-wise conditions first and
    short-circuits on a false result. This double deliberately calls
    the count on every item first, so a duplicate spends quota even
    when the ordinary condition will later reject it.
    """
    def __init__(self, ordinary, count):
        super(EagerIntersection, self).__init__(count, ordinary)
        self._ordinary = ordinary
        self._quota = count

    def call_predicate(self, item):
        counted = self._quota.call_predicate(item)
        if not counted:
            return False
        return self._ordinary.call_predicate(item)


class StickyCount(AcceptedCount):
    """Double for a state-reusing rule: a collection is only
    initialized once per enduring acceptance object, so the second
    batch inherits the first batch's spent quota.
    """
    def start_collection(self):
        if self._count is None:
            self._limit = self.number
            self._count = 0

    def start_group(self, key):
        if self._count is None:
            self._limit = self.number
            self._count = 0


class CrashOnSecondDuplicate(object):
    """Predicate that raises ``RuntimeError`` on the second duplicate.

    Used to interrupt a run *inside* the acceptance pipeline, after
    the first duplicate has already spent quota. The error is a test
    fixture, not a rule change.
    """
    def __init__(self):
        self.calls = 0
        self._raised = False

    def __call__(self, value):
        if value == 'dup' and not self._raised:
            self.calls += 1
            if self.calls >= 2:
                self._raised = True
                raise RuntimeError(
                    'ordinary condition crashed on second duplicate')
        return True


def interrupted_duplicate_rule(count):
    """Compose the frozen ordinary conditions with *count*.

    The first duplicate reaches the quota; the second raises from the
    ordinary condition. This gives the same controlled objects and
    order as the other entries while exercising an interrupted run.
    """
    return (
        accepted.args('dup')
        & accepted.args(CrashOnSecondDuplicate())
        & count
    )


class FirstMatchOnly(AcceptedTolerance):
    """Double for an exchangeable ordinary condition that was replaced
    by a stateful one: only the first in-range deviation is forgiven,
    regardless of which value or position presents it.
    """
    def __init__(self, *args, **kwds):
        super(FirstMatchOnly, self).__init__(*args, **kwds)
        self._used = False

    def start_collection(self):
        self._used = False

    def call_predicate(self, item):
        matched = super(FirstMatchOnly, self).call_predicate(item)
        if matched and not self._used:
            self._used = True
            return True
        return False


def deviation_pair_data():
    """Return two small deviations that are interchangeable.

    Only the tolerance branch covers them; the percent branch is set
    low enough that it never helps. Ordering either deviation first
    must produce the same remaining set under exchangeable ordinary
    conditions.
    """
    return OrderedDict([
        ('tray-1', ['dev-a', 'dev-b']),
    ])


def deviation_pair_reversed_data():
    return OrderedDict([
        ('tray-1', ['dev-b', 'dev-a']),
    ])


DEVIATIONS = OrderedDict([
    ('dev-a', Deviation(+2, 100)),
    ('dev-b', Deviation(+1, 100)),
])


def _deviation_requirement(identifier):
    return DEVIATIONS[identifier]



def baseline_group_budget():
    """Ordered rule with a per-tray duplicate budget (correct)."""
    return accepted.tolerance(2) | (
        accepted.args('dup') & accepted.count(1, scope='group')
    )


def baseline_whole_budget():
    """Ordered rule with a whole-run duplicate budget (correct)."""
    return accepted.tolerance(2) | (
        accepted.args('dup') & accepted.count(1)
    )


def baseline_ordinary_union():
    """Two exchangeable ordinary conditions composed with union."""
    return accepted.tolerance(2) | accepted.percent(0.02)


def baseline_quota_intersection():
    """Ordinary condition AND a group-scoped quota (correct)."""
    return accepted.args('dup') & accepted.count(1, scope='group')


def baseline_reuse_control():
    """Whole-scope acceptance reused across two batches (correct)."""
    return accepted([Extra('dup')], scope='whole')


# --------------------------------------------------------------------
# Three reviewer-facing entry points.
# --------------------------------------------------------------------

from . import _unittest as unittest


class TestEntryOneSingleTrayRule(unittest.TestCase):
    """Entry 1: one tray at a time.

    Reviewer check: the deviation is forgiven only by the ordinary
    branch, the seal is always rejected, and at most one duplicate is
    forgiven under a whole-run budget.
    """

    def test_group_budget_forgives_one_duplicate_per_tray(self):
        differences = remaining_differences(
            baseline_group_budget(), tray_data())

        self.assertEqual(sorted(differences), ['tray-1'])
        self.assertEqual(
            difference_classes(differences, 'tray-1'),
            [Missing, RegisteredExtra],
        )
        self.assertEqual(occurrence_numbers(differences, 'tray-1'), [2])
        self.assertNotIn('tray-2', differences)

    def test_whole_budget_spends_once_across_both_trays(self):
        differences = remaining_differences(
            baseline_whole_budget(), tray_data())

        self.assertEqual(sorted(differences), ['tray-1', 'tray-2'])
        self.assertEqual(occurrence_numbers(differences, 'tray-1'), [2])
        self.assertEqual(occurrence_numbers(differences, 'tray-2'), [3])

    def test_missing_item_is_never_forgiven(self):
        differences = remaining_differences(
            baseline_group_budget(), tray_data())

        self.assertIn(Missing('seal'), differences['tray-1'])

    def test_equal_objects_match_registered_objects(self):
        plain = remaining_differences(
            baseline_whole_budget(), tray_data(), plain=True)
        registered = remaining_differences(
            baseline_whole_budget(), tray_data(), plain=False)

        self.assertEqual(sorted(plain), sorted(registered))
        for tray in plain:
            self.assertEqual(
                [x.args for x in plain[tray]],
                [x.args for x in registered[tray]],
            )


class TestEntryTwoCrossTrayDecoupling(unittest.TestCase):
    """Entry 2: two trays, including a literal duplicate across them.

    Reviewer check: the quota spent in the first tray is not available
    to the second tray when the rule is group-scoped, and the literal
    duplicate in the second tray is a separate object.
    """

    def test_literal_duplicate_in_second_tray_is_distinct(self):
        differences = remaining_differences(
            baseline_group_budget(), tray_data())

        remaining_first = occurrence_numbers(differences, 'tray-1')
        remaining_second = occurrence_numbers(differences, 'tray-2')
        self.assertEqual(remaining_first, [2])
        self.assertEqual(remaining_second, [])
        self.assertNotIn(1, remaining_first)
        self.assertNotIn(3, remaining_first)

    def test_plain_duplicates_are_separate_occurrences(self):
        differences = remaining_differences(
            baseline_whole_budget(), tray_data(), plain=True)

        self.assertEqual(len(differences['tray-1']), 2)
        self.assertEqual(len(differences['tray-2']), 1)

    def test_changed_duplicate_is_absorbed_by_deviation_branch(self):
        differences = remaining_differences(
            accepted.tolerance(2) | (
                accepted.args('dup') & accepted.count(1)
            ),
            changed_duplicate_data(),
        )

        self.assertEqual(
            difference_classes(differences, 'tray-1'),
            [Missing, Deviation],
        )
        self.assertNotIn(RegisteredExtra, difference_classes(differences, 'tray-1'))

    def test_ordinary_union_is_order_independent(self):
        forward = remaining_differences(
            accepted.tolerance(2) | accepted.percent(0.02), tray_data())
        reverse = remaining_differences(
            accepted.percent(0.02) | accepted.tolerance(2), tray_data())

        self.assertEqual(forward, reverse)

    def test_two_exchangeable_conditions_accepted_same_set(self):
        acceptance = accepted.tolerance(2) | accepted.percent(0.001)
        forward = remaining_deviation_differences(
            acceptance, deviation_pair_data())
        reverse = remaining_deviation_differences(
            acceptance, deviation_pair_reversed_data())

        self.assertEqual(forward, {})
        self.assertEqual(reverse, {})

    def test_stateful_substitution_leaves_a_different_object(self):
        correct = accepted.tolerance(2) | accepted.percent(0.001)
        stateful = FirstMatchOnly(2) | accepted.percent(0.001)

        correct_forward = remaining_deviation_differences(
            correct, deviation_pair_data())
        stateful_forward = remaining_deviation_differences(
            stateful, deviation_pair_data())

        self.assertEqual(correct_forward, {})
        self.assertEqual(stateful_forward, {
            'tray-1': [Deviation(+1, 100)],
        })
        self.assertNotEqual(correct_forward, stateful_forward)


class TestEntryThreeStateAndControls(unittest.TestCase):
    """Entry 3: state across batches and a same-shape control.

    Reviewer check: a correct rule resets its allowance for a new
    batch, while an explicitly reused whole-scope acceptance is
    allowed to remember that its single matching item was consumed.
    """

    def test_one_shared_count_instance_is_order_sensitive(self):
        shared = AcceptedCount(1)
        acceptance = (
            (AcceptedTolerance(2) & shared)
            | (accepted.args('dup') & shared)
        )
        forward = remaining_differences(acceptance, tray_data())
        reverse = remaining_differences(acceptance, reversed_tray_data())

        self.assertEqual(sorted(forward), ['tray-1', 'tray-2'])
        self.assertEqual(occurrence_numbers(forward, 'tray-1'), [1, 2])
        self.assertEqual(occurrence_numbers(forward, 'tray-2'), [3])
        self.assertEqual(sorted(reverse), ['tray-1'])
        self.assertEqual(difference_classes(reverse, 'tray-1'),
                         [Deviation, Missing, RegisteredExtra, RegisteredExtra])
        self.assertNotEqual(forward, reverse)

    def test_shared_group_count_does_not_grant_per_mention_quota(self):
        """Measure what the current library does with a shared group count.

        The one shared instance resets its counter per tray, but the
        deviation branch intersects with the same counter first. In
        the first tray the deviation spends the per-tray allowance,
        so both duplicates remain. This records the actual result of
        the difficult-table expression; it does not prescribe that a
        shared mention is a separate allocation.
        """
        shared = AcceptedCount(1, scope='group')
        acceptance = (
            (AcceptedTolerance(2) & shared)
            | (accepted.args('dup') & shared)
        )
        forward = remaining_differences(acceptance, tray_data())
        reverse = remaining_differences(acceptance, reversed_tray_data())

        self.assertEqual(
            occurrence_numbers(forward, 'tray-1'), [1, 2])
        self.assertEqual(
            occurrence_numbers(reverse, 'tray-1'), [1, 2])
        self.assertEqual(forward, reverse)

    def test_separate_count_instances_are_stable_for_a_fixed_order(self):
        """Two allocations are not the same as one shared allocation.

        A per-branch count is still whole-scoped, so the reversed run
        can spend a branch's count on the second tray while the first
        tray still presents duplicates. The point of this control is
        that its result is stable for a *fixed* order--it does not
        promise order-independence.
        """
        acceptance = (
            (AcceptedTolerance(2) & AcceptedCount(1))
            | (accepted.args('dup') & AcceptedCount(1))
        )
        forward = remaining_differences(acceptance, tray_data())
        backward = remaining_differences(acceptance, reversed_tray_data())

        self.assertEqual(sorted(forward), ['tray-1', 'tray-2'])
        self.assertEqual(occurrence_numbers(forward, 'tray-1'), [2])
        self.assertEqual(occurrence_numbers(forward, 'tray-2'), [3])
        self.assertEqual(sorted(backward), ['tray-1'])
        self.assertEqual(
            occurrence_numbers(backward, 'tray-1'), [1, 2])

    def test_count_resets_for_a_new_batch(self):
        before = remaining_differences(
            accepted.args('dup') & accepted.count(1),
            batch_data('tray-1', [1, 2]),
        )
        after = remaining_differences(
            accepted.args('dup') & accepted.count(1),
            batch_data('tray-2', [3]),
        )

        self.assertEqual(occurrence_numbers(before, 'tray-1'), [2])
        self.assertEqual(after, {})

    def test_reset_after_interrupted_run(self):
        """An interrupted run must not lend its spent quota forward.

        The first run is interrupted after its first duplicate has
        spent the quota. The second batch is then presented alone;
        a rule that resets correctly accepts it, while a rule that
        saves leftover state rejects it.
        """
        fresh = interrupted_duplicate_rule(accepted.count(1))
        sticky = interrupted_duplicate_rule(StickyCount(1))
        first_batch = {
            'tray-1': [RegisteredExtra('dup', 1), RegisteredExtra('dup', 2)]
        }

        for acceptance in (fresh, sticky):
            try:
                with acceptance:
                    raise ValidationError(first_batch)
            except RuntimeError:
                pass

        fresh_next = remaining_differences(
            fresh, batch_data('tray-2', [3]))
        sticky_next = remaining_differences(
            sticky, batch_data('tray-2', [3]))

        self.assertEqual(fresh_next, {})
        self.assertEqual(occurrence_numbers(sticky_next, 'tray-2'), [3])
        self.assertNotEqual(fresh_next, sticky_next)

    def test_reused_whole_acceptance_remembers_consumption(self):
        """A reused whole-scope acceptance remembers the first batch.

        The correct rule is not asked to forget: reusing the same
        acceptance object is an explicit signal that its single
        whole-scope match was already consumed.
        """
        acceptance = baseline_reuse_control()

        first = remaining_differences(
            acceptance, batch_data('tray-1', [1]))
        second = remaining_differences(
            acceptance, batch_data('tray-2', [3]))

        self.assertEqual(occurrence_numbers(first, 'tray-1'), [1])
        self.assertEqual(occurrence_numbers(second, 'tray-2'), [3])


class TestDefectiveDoubles(unittest.TestCase):
    """Each defective double must fail a test for a locatable reason.

    These are test-only substitutes. The rule classes in
    ``datatest.acceptances`` are not edited.
    """

    def test_group_leak_names_the_second_tray(self):
        correct = baseline_group_budget()
        leaky = accepted.tolerance(2) | (
            accepted.args('dup') & LeakyGroupCount(1, scope='group')
        )

        correct_remaining = remaining_differences(correct, tray_data())
        leaky_remaining = remaining_differences(leaky, tray_data())

        self.assertEqual(sorted(correct_remaining), ['tray-1'])
        self.assertIn('tray-2', leaky_remaining)
        self.assertEqual(occurrence_numbers(leaky_remaining, 'tray-2'), [3])
        self.assertEqual(occurrence_numbers(leaky_remaining, 'tray-1'), [2])
        self.assertNotEqual(correct_remaining, leaky_remaining)

    def test_eager_intersection_names_the_starved_duplicate(self):
        """A quota spent before the ordinary check starves a duplicate.

        Both rules grant one duplicate per tray. The correct rule
        short-circuits and keeps occurrence=2; the eager double
        spends the quota on occurrence=1 before evaluating the
        ordinary condition for it, so both duplicates survive.
        """
        eager = EagerIntersection(
            accepted.args('dup'),
            accepted.count(1, scope='group'),
        )
        correct = baseline_quota_intersection()

        eager_remaining = remaining_differences(eager, tray_data())
        correct_remaining = remaining_differences(correct, tray_data())

        self.assertEqual(
            occurrence_numbers(eager_remaining, 'tray-1'), [1, 2])
        self.assertEqual(
            occurrence_numbers(correct_remaining, 'tray-1'), [2])
        self.assertIn(Deviation(+1, 100), eager_remaining['tray-1'])
        self.assertIn(Deviation(+1, 100), correct_remaining['tray-1'])

    def test_sticky_count_names_the_second_batch(self):
        acceptance = accepted.args('dup') & StickyCount(1)

        first = remaining_differences(
            acceptance, batch_data('tray-1', [1, 2]))
        second = remaining_differences(
            acceptance, batch_data('tray-2', [3]))

        self.assertEqual(occurrence_numbers(first, 'tray-1'), [2])
        self.assertEqual(occurrence_numbers(second, 'tray-2'), [3])

    def test_equal_counts_with_different_source_trays_are_told_apart(self):
        single_forward = remaining_differences(
            accepted.count(1), single_duplicate_data())
        single_reverse = remaining_differences(
            accepted.count(1), single_duplicate_reversed_data())

        self.assertEqual(
            sum(len(x) for x in single_forward.values()),
            sum(len(x) for x in single_reverse.values()),
        )
        self.assertEqual(sorted(single_forward), ['tray-2'])
        self.assertEqual(sorted(single_reverse), ['tray-1'])
        self.assertNotEqual(single_forward, single_reverse)

    def test_frozen_rule_classes_are_not_modified(self):
        """The doubles live in this module; the shipped rules do not.

        The doubles above are subclasses defined in the test module,
        so behavior can be compared without touching the classes that
        production imports.
        """
        from datatest.acceptances import AcceptedCount
        from datatest.acceptances import IntersectedAcceptance

        self.assertFalse(
            issubclass(LeakyGroupCount, IntersectedAcceptance))
        self.assertEqual(
            LeakyGroupCount.__module__, self.__class__.__module__)
        self.assertEqual(
            StickyCount.__module__, self.__class__.__module__)
        self.assertEqual(
            EagerIntersection.__module__, self.__class__.__module__)
        self.assertEqual(
            AcceptedCount.start_collection.__module__,
            'datatest.acceptances')

