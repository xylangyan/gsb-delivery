Coverage checked sums
=====================

Archive batches are stored as ORC files where each block is a stripe.
Month-end subtotals are cheap to take from the stripe statistics kept in
the file footer ("the directory"), because reading statistics never
decodes a stripe body. Directory statistics are not guaranteed to carry a
sum, though: a writer omits the ``sum`` field when it cannot be computed,
for example when an aggregate overflows. In that case the simple, file
level report may still print a number, while one of the stripes has no
sum of its own.

The :mod:`pyorc.coverage` module audits stripe sums before trusting them:

1. Every stripe's directory statistics are inspected first.
2. A stripe whose column has zero non-null values is accepted as a
   null-only zero and its body is never opened.
3. A stripe whose non-empty row groups all carry a ``sum`` keeps that
   directory value.
4. A stripe with non-null values but without a ``sum`` is re-summed from
   the column data, using a projected reader that decodes only the
   selected column.
5. If such a stripe is marked unavailable (its body is offline) the
   batch cannot get a final amount: the report keeps the proven subtotal
   of the covered stripes and records the missing coverage.

Null-only stripes and stripes whose values simply cancel out to zero are
reported separately, together with the original stripe location and the
decimal scale adopted for rendering.

.. note::

    Decimal arithmetic uses :class:`decimal.Decimal`, so totals are exact
    and are only padded to the column scale when formatted; they are not
    rounded during summation.

Basic usage
-----------

.. code-block:: python

    from pyorc.coverage import coverage_report

    report = coverage_report(open("batch.orc", "rb"), "amount")
    report.complete            # True
    report.formatted_total()   # '3.490'
    report.read_stripes        # (2,)
    print(report.describe())

When a stripe without a directory sum is offline, pass its index in
``unavailable``. The total then stays unavailable instead of guessing:

.. code-block:: python

    report = coverage_report(
        open("batch.orc", "rb"), "amount", unavailable=(2,)
    )
    report.complete            # False
    report.formatted_total()   # 'UNAVAILABLE'
    report.proven_subtotal     # Decimal('3.500')
    report.missing_stripes     # (2,)

Reference
---------

.. automodule:: pyorc.coverage
    :members:
    :undoc-members:
