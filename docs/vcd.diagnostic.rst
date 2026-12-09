==================
``vcd.diagnostic``
==================

.. automodule:: vcd.diagnostic

The diagnostic-bench engine builds reopenable short-window products from two
or more VCD captures, workshop clock-calibration tickets and the registered
master alias registry.  It streams VCD tokens with :func:`vcd.reader.tokenize`
and applies the half-open ``[left, right)`` common-time window, the
half-open raw-tick segment ownership rule, physical-wire identity gating,
conflict edge preservation and the distinct ``unknown`` / ``highz`` /
``undetermined`` state positions.

A runnable two-file scenario with generated v1/v2 products and a walkthrough
of every rule lives in ``examples/bench-bundle/DEMO.md``.

Command line
------------

.. code-block:: console

   python -m vcd.diagnostic build --bundle examples/bench-bundle
   python -m vcd.diagnostic reopen examples/bench-bundle/products/W1/v001/window.json
   python -m vcd.diagnostic supplement --bundle examples/bench-bundle \
       --ticket examples/bench-bundle/supplement-tickets/CT-A-3-gap.json \
       --window 100:340 --window-id W1 --register

API
---

.. autofunction:: build_window
.. autofunction:: open_product
.. autofunction:: diff_products
.. autofunction:: classify_value
.. autofunction:: as_time

.. autoclass:: DiagnosticBench
   :members:

.. autoclass:: WindowProduct
   :members:

.. autoclass:: ProductArchive
   :members:

.. autoclass:: WindowRequest
   :members:

.. autoclass:: CalibrationIndex
   :members:

.. autoclass:: IdentityRegistry
   :members:

.. autoclass:: ClockSegment
   :members:

.. autoclass:: AliasRecord
   :members:

.. autoclass:: LiteralRef
   :members:

.. autoclass:: Position
   :members:
