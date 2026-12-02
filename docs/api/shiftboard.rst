Shift Board
===========

.. module:: babel.shiftboard

The optional shift-board (班牌) output turns recorded UTC shift rows into a
locale-formatted local board that stays unambiguous across repeated
wall-clock hours (for example the DST fall-back of ``America/New_York``),
and re-checks published wording against real-zone UTC candidates using the
shared handover numbers, row order and signed durations.

The same API is available through the ``babel.shift_board`` module and via
lazy aliases on :mod:`babel.dates` and the top-level :mod:`babel` package.

Board Model
-----------

.. autoclass:: ShiftBoard
   :members:
   :special-members: __init__

.. autoclass:: ShiftRow
   :members:

.. autoclass:: EndpointRef
   :members:
   :special-members: __init__

.. autoclass:: Handover
   :members:

.. autoclass:: EndpointReading
   :members:

Results
-------

.. autoclass:: PublishedBoard
   :members:

.. autoclass:: VerificationReport
   :members:

.. autoclass:: Reconciliation
   :members:

Entry Points
------------

.. autofunction:: format_shift_board

.. autofunction:: publish_shift_board

.. autofunction:: render_shift_board

.. autofunction:: build_shift_board

.. autofunction:: verify_board_text

.. autofunction:: verify_shift_board

.. autofunction:: reconstruct_shift_board

.. autofunction:: reconcile_shift_board

Low-Level Helpers
-----------------

.. autofunction:: enumerate_utc_candidates

.. autofunction:: parse_endpoint_reading

.. autofunction:: parse_board_text

.. autofunction:: format_numeric_offset

.. autofunction:: solve_readings
