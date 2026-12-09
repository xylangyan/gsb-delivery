Reconciliation of flow-meter readings
======================================

The :mod:`quantities.reconcile` subpackage reconciles flow-meter readings
that are registered in different volume units.  The actual volume of a
reading differs from its indicated volume by two signed contributions,
both measured in real volume units:

* a **correction** shared by every reading covered by the same
  calibration ticket (the ticket declares the allowed interval and the
  meters and readings it actually covers);
* an individual **deviation** granted to that reading alone.

All arithmetic is exact (rational).  Readings registered in different
units are converted through cubic metres without floating-point drift,
and readings that share a calibration ticket keep that shared unknown in
common, so it cancels exactly in differences.  This avoids the over-wide
interval obtained when jointly calibrated meters are treated as
independent.

A minimal batch
---------------

Readings carry an indicated volume, a standard uncertainty (preserved but
never treated as a hard constraint), and the approved interval for their
individual deviation::

    import quantities as pq
    from quantities.reconcile import (
        CalibrationTicket, Reading, ReconciliationEngine,
        TotalTicket, VersionedStore,
    )

    store = VersionedStore()
    engine = ReconciliationEngine(store)

    store.add_reading(Reading.create(
        1, "A", pq.Quantity(100, "L"), pq.Quantity(0.5, "L"),
        deviation_lower=-1, deviation_upper=1))
    store.add_reading(Reading.create(
        2, "B", pq.Quantity(50000, "mL"), pq.Quantity(200, "mL"),
        deviation_lower=-2000, deviation_upper=2000))

    # One shared signed correction, in cubic-metre-equivalent units.
    store.add_calibration(
        CalibrationTicket.create("C1", ["A", "B"], [1, 2], -2, 2, "L"))
    # A total ticket pins the actual total of readings 1 and 2.
    store.add_total(TotalTicket.create("T1", [1, 2], "L", 146, 154))

Endpoints and witnesses
-----------------------

Every output is an interval whose two endpoints are independently
reachable::

    result = engine.total("T1")
    result.lower          # Fraction(146)
    result.upper          # Fraction(154)
    result.unit           # 'L'

Each endpoint carries a witness: the shared correction, every individual
deviation and the resulting actual volume, reading by reading, that
simultaneously satisfies every applicable ticket::

    engine.verify_witness(result.lower_witness, store.at())   # True

A difference may use a single reading, a group of readings or a
total-ticket id as either route.  Shared readings and shared corrections
cancel exactly::

    engine.difference(1, 2)                 # reading minus reading
    engine.difference("T1", [2])            # ticket route minus a group
    engine.difference(1, 1).confirmed_zero  # True

Statuses
--------

Results never raise for bad data; they report a :class:`~quantities.reconcile.Status`:

* ``UNKNOWN_UNIT`` -- a unit name is not recognised;
* ``INCOMPATIBLE_DIMENSION`` -- a value is not a volume;
* ``CONFIRMED_ZERO`` -- both endpoints are exactly zero;
* ``INFEASIBLE`` -- the complete set of applicable tickets has no common
  feasible assignment, and ``result.conflicts`` names the contradicting
  tickets;
* ``ACTIVE`` and ``SUPERSEDED`` -- normal lifecycle states.

Versioning and scoping
----------------------

Each mutation advances an immutable batch version.  A re-signing only
constrains the connected component it touches, so an unrelated component
that grows tenfold does not enlarge what a query reads::

    engine.scope_size([1])              # (variables, constraints) read

Issued outputs can be pinned to the current version and reopened later,
even after a conflicting re-signing::

    issuance_id, issued = engine.issue("total", "T1")
    # ... later, after a conflicting ticket is added ...
    engine.reopen(issuance_id).result   # recomputed at the original version

``engine.conflicts()`` lists every infeasible component with the
contradicting ticket ids, and ``engine.last_consistent_version()`` gives
the most recent version with no conflict anywhere.
