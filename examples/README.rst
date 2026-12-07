Joint submission roster examples
================================

``joint-roster.json`` is a sixteen-segment manifest used to exercise
independent segment solving and a cross-segment binding.  The first
binding joins ``S01A`` with ``S02A``.  The second binding joins
``S07A`` with ``S08B``; both ends are locked, so only that connected
component conflicts while the other segments remain independently
valid.

Run it with::

    python -m datatest.roster examples/joint-roster.json

Exit status is 0 when a valid roster exists and 1 when the locked
component can not be satisfied.  The JSON receipt contains each
segment's original order, the real original positions, the original
``validate.order`` result, the withheld items, and the final
``validate.order`` result at both exits.
