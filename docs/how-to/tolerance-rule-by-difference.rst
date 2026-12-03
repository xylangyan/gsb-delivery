.. py:currentmodule:: datatest

.. meta::
    :description: How to judge a tolerance-rule migration by differences,
                  not by failure counts.
    :keywords: datatest, tolerance, regression, acceptance, whole, group,
               quota, count


###################################################
How to Judge a Tolerance-Rule Migration by Its Diff
###################################################

This one-page guide is for a receiving-inspection reviewer who must
decide whether moving a tolerance rule from a script into a table
configuration changed *which item* and *which location* lost its
allowance. Do not decide this from the number of remaining
differences.

The regression fixtures referenced here live in
``tests/test_tolerance_rule_regression.py``. The shipped rule code in
``datatest/acceptances.py`` is unchanged.


Three Entry Points
==================

**Entry 1 -- One tray at a time.**
``TestEntryOneSingleTrayRule`` checks the first tray alone: a small
deviation is forgiven by the ordinary tolerance branch, the seal
is never forgiven, and only one duplicate is forgiven. Run the
group-scoped and whole-scoped quotas on the same fixed sample. The
group-scoped rule leaves only the first tray's second duplicate;
the whole-scoped rule also leaves the second tray's duplicate
(occurrence 3).

**Entry 2 -- Two trays and a literal duplicate.**
``TestEntryTwoCrossTrayDecoupling`` checks that a duplicate
that is literally equal to one in the first tray is a separate
object in the second tray. It also checks a changed duplicate
that only the deviation branch can forgive, and compares a
union against an intersection. Run the samples in both tray
orders.

**Entry 3 -- State, reuse, and control.**
``TestEntryThreeStateAndControls`` checks what one acceptance
object does across batches: the correct rule resets after an
interrupted run, while a rule that saves leftover state rejects
the next batch's lone duplicate. A reused whole-scope acceptance
is the control: it is allowed to remember that its one match was
already consumed.


What to Read From a Diff
========================

For every failed run, record these three facts, in this order:

1. **Location.** Which tray key survives? ``tray-1`` means the
   first tray lost the allowance; ``tray-2`` means the second
   tray did. A key that appears only in one order tells you
   where the state was spent.

2. **Object.** Which occurrence number survives? ``occurrence=1``
   means the *first* duplicate kept no allowance; ``occurrence=2``
   means the *second* did. ``Missing('seal')`` and
   ``Deviation(+1, 100)`` are different objects and must never be
   treated as interchangeable.

3. **Kind.** Is the survivor the item that should have been
   rejected (the seal), the item the ordinary condition should
   have forgiven, or a duplicate in the tray whose allowance was
   borrowed?

Two runs with the same number of differences are **not** the
same rule. The deliberate same-count pair is
``test_equal_counts_with_different_source_trays_are_told_apart``:
both runs leave exactly one duplicate, but one leaves it in
``tray-2`` and the other in ``tray-1``. The assertion compares
the remaining keys, not the count.


The Three Bad Behaviors, and Their Tells
========================================

Each behavior is reproduced by a test-only double. The frozen
rule classes are not edited.

**Whole-tray quota leak.**
``LeakyGroupCount`` carries a group-scoped allowance across tray
boundaries. Tells: the run leaves ``occurrence=3`` in ``tray-2``
even though the rule asked for a per-tray quota, and the
first-tray result still looks correct.

**Intersection spends the quota before finding the ordinary
condition false.**
``EagerIntersection`` calls the quota first instead of
short-circuiting. Tells: both ``occurrence=1`` and
``occurrence=2`` survive in ``tray-1``, and the ordinary
deviation is still present. The correct short-circuit leaves
only ``occurrence=2`` because the first duplicate is forgiven
and the second consumes the quota.

**Exception leaves leftover state for the next batch.**
``StickyCount`` initializes its allowance only once. Tells: the
first batch leaves ``occurrence=2`` but the next batch leaves
``occurrence=3`` as well; the correct rule's next batch is
accepted. ``test_reset_after_interrupted_run`` interrupts a
run after the first duplicate has spent quota and then presents
the next batch alone.


The Shared ``count`` Object in the Difficult Table
==================================================

A table can mention the *same* ``count`` object in two expressions.
In the current library, each mention is a Boolean test, not a
fresh quota. The regression expression is:

.. code-block:: python

    q = accepted.count(1)
    rule = (accepted.tolerance(2) & q) | (accepted.args('dup') & q)

With the controlled sample, the current library evaluates this
expression as follows (actual run, not assumed):

* tray-1 first: ``{'tray-1': [Missing('seal'), RegisteredExtra('dup',
  occurrence=1), RegisteredExtra('dup', occurrence=2)],
  'tray-2': [RegisteredExtra('dup', occurrence=3)]}``
* tray-2 first: ``{'tray-1': [Deviation(+1, 100), Missing('seal'),
  RegisteredExtra('dup', occurrence=1), RegisteredExtra('dup',
  occurrence=2)]}``

So neither the number of mentions nor the evaluation order is
guaranteed by the shipping semantics. The expression spends one
whole-run quota and then fails closed on the rest. Do not encode
an expectation that every mention receives its own allowance.

The group-scoped variant does **not** simply grant one duplicate
per tray. The shared counter resets per tray, but the deviation
intersection consumes that same per-tray counter first. The
measured result keeps both first-tray duplicates, whichever tray
is encountered first:

.. code-block:: python

    q = accepted.count(1, scope='group')
    rule = (accepted.tolerance(2) & q) | (accepted.args('dup') & q)

.. code-block:: none

    {'tray-1': [Missing('seal'), RegisteredExtra('dup', occurrence=1),
                RegisteredExtra('dup', occurrence=2)]}

For a per-tray result that forgives one duplicate after the
deviation check, use two separate ``count`` instances, one per
branch, and treat them as separate allocations.


What This Does Not Prove
========================

Running the baseline and a double and checking that the baseline
has fewer differences does not prove the rules are equivalent.
The regression suite therefore asserts the surviving key, the
surviving occurrence number, and the difference class. It
deliberately avoids "same count" assertions except for the one
pair above, which exists precisely to show that equal counts
can hide different locations.
