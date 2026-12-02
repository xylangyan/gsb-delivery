Reconciling releases across a classification revision
======================================================

An editing desk often receives two monthly tables for the same indicator:

- an **old release** that publishes only a coarse industry code (for example
  ``A``) rounded to one decimal place, as ``2.4%``; and
- a **new release** that splits ``A`` into ``A1`` and ``A2`` and also gives
  trustworthy counts.

The new release may even provide two overlapping views, such as
region × industry and industry × region.  This example shows how
:mod:`sdmx.reconcile` turns them into comparable year-on-year changes, and how it
distinguishes a *recomputable* change from one known only as a range.

All arithmetic is exact (:class:`fractions.Fraction`).  Nothing is guessed from
floating-point comparisons.

Inputs
------

We start from a classification map and a ledger of trustworthy count
statements.  A statement is a total over a *coverage*: one cell, a subtotal, or a
regional total.  A missing count is simply absent; it is never recorded as zero.

.. code-block:: python

    from sdmx.reconcile import Cell, ClassificationMap, CountLedger

    # Old code A split into new codes A1 and A2
    cmap = ClassificationMap({"A": ["A1", "A2"]})

    ledger = CountLedger()

    # Table 1: region view. The numerator is only trustworthy as an R1 subtotal.
    ledger.add("numerator", 24, Cell(region="R1", industry="*", period="2025"))
    ledger.add("denominator", 1000, Cell(region="R1", industry="*", period="2025"))

    # Table 2: industry view. The industry denominators are complete totals,
    # giving the missing denominator complement by subtraction.
    ledger.add("numerator", 15, Cell(region="R1", industry="A1", period="2025"))
    ledger.add("denominator", 600, Cell(region="R1", industry="A1", period="2025"))
    ledger.add("denominator", 400, Cell(region="R1", industry="A2", period="2025"))

    # 2026 counts are exact for both industries
    ledger.add("numerator", 18, Cell(region="R1", industry="A1", period="2026"))
    ledger.add("denominator", 600, Cell(region="R1", industry="A1", period="2026"))
    ledger.add("numerator", 12, Cell(region="R1", industry="A2", period="2026"))
    ledger.add("denominator", 400, Cell(region="R1", industry="A2", period="2026"))

Comparing a published rate with derived counts
----------------------------------------------

.. code-block:: python

    from sdmx.reconcile import PublishedIndicator, Reconciler

    rec = Reconciler(ledger, cmap)

    old = rec.indicator(
        "old-A-2025", "A",
        value="2.4", decimals=1, period="2025",
        document="旧版月报",
        precision_source="新版说明: 旧版按 1 位小数四舍五入",
    )

    new = PublishedIndicator.derived(
        "new-A-2026",
        {
            Cell(region="R1", industry="A1", period="2026"),
            Cell(region="R1", industry="A2", period="2026"),
        },
        period="2026",
    )

    block = rec.compare(old, new)
    print(block.status)        # Status.RECOMPUTABLE
    print(block.previous_rate)  # [0.024, 0.024]  (2.4 %, exact on this coverage)
    print(block.current_rate)   # [0.030, 0.030]  (3.0 %)
    print(block.yoy)            # [25, 25]        (+25 %)

The old release's decimal precision is taken from the new release's explanatory
note (`precision_source`), so the old ``2.4%`` is interpreted as the half-open
interval ``[2.35, 2.45)`` rather than an exact 2.4.  Because both rates happen to
be uniquely determined on the common coverage, the year-on-year change is
labelled *recomputable*.

.. code-block:: python

    for row in rec.report.table():
        print(row)

Missing and zero
----------------

A missing marker is *not* a zero, even if the SDMX observation carries ``0`` as a
placeholder.  Conversely, a numeric zero without a missing status is a genuine
zero and stays in comparable coverage.

.. code-block:: python

    from sdmx.reconcile import Observation

    assert Observation(0, status="M").is_missing
    assert Observation.zero().is_confirmed_zero

Range-only results
-------------------

When the trustworthy counts do not pin down a rate, the block is reported as
:attr:`~sdmx.reconcile.Status.RANGE` with explicit lower and upper bounds.  An
editor can then quote the known range rather than a spurious point estimate:

.. code-block:: python

    print(block.status)  # Status.RANGE, if the split denominators were absent
    print(block.yoy)     # [low, high]

Joint verification
-------------------

Two indicators can each be individually possible and yet be jointly
impossible.  :meth:`~sdmx.reconcile.Report.joint_check` reports the conflicting
observed range, the classification cells, and each indicator's rounding
conditions and alternative bounds:

.. code-block:: python

    j = rec.joint_check(indicator_1, indicator_2)
    if not j:
        c = j.conflict
        print(c.overlap)                # the shared observed cells
        print(c.rounding_conditions)   # e.g. "1 decimal place(s), half_up, percent=True"

Day-to-day SDMX
---------------

If no cross-release reconciliation is required, use :mod:`sdmx` exactly as
before.  :mod:`sdmx.reconcile` is an optional module and performs no work
unless it is imported and called.
