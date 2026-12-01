Observation backfill service
****************************

The :mod:`pyorc.backfill` module implements a backfill query service for
patrol-station archives.  A parent record (one station reading) carries a
group of observations stored as a list of structs, where the temperature and
the quality flag live in the *same* list element::

    struct<parent_id:int, station:string, status:string, body:string,
           observations:array<struct<temp:int, qc:string>>>

A backfill hit is a parent record for which at least one concrete observation
satisfies every condition on that one element.  The result keeps the original
file label, the parent's counting position and the original position of the
matching observation inside the list.

Two archive generations can be queried together.  A legacy table may declare
the observation list without the whole-column quality field
(``observations.qc``).  The missing field is reported as *missing field
evidence*: the same-element branch is unevaluable for that source, and its
observations are never counted as explicitly rejected.  When the query also
has a branch that a top-level parent column can satisfy on its own (for
example ``status == "verified"`` combined with OR), parents confirmed by that
branch are still returned from the legacy archive.

The service reuses the unchanged :class:`pyorc.Reader` column projection and
the stripe/row-index-group statistics exposed by :class:`pyorc.Stripe`.
Provably impossible stripe or row groups are skipped with statistics; when
statistics cannot settle a same-element conjunction, only the necessary
projected columns are read back and evaluated exactly.  Wide irrelevant
columns (such as a large ``body`` text) are never projected.

Example
=======

The repository ships a self-contained, self-checking local example that builds
two ORC archives with at least two stripes each and exercises every case
described above::

    .venv/bin/python examples/backfill_patrol_example.py

It writes the ORC files and a JSON audit report under
``examples/backfill_data/`` and exits non-zero if any guarantee is violated.

A minimal programmatic query looks like this:

.. code-block:: python

    from pyorc import BackfillService, BackfillQuery, gt, eq

    query = BackfillQuery(
        same_element=(gt("temp", 10), eq("qc", "pass")),
    )
    report = BackfillService().query(
        ["examples/backfill_data/patrol_current.orc",
         "examples/backfill_data/patrol_legacy.orc"],
        query,
    )

    for hit in report.hits:
        print(hit.file, hit.parent_number, hit.observation_index, hit.observation)

    print(report.audit_text())
    print(report.to_json())

A combined query with an independently satisfiable top-level status branch:

.. code-block:: python

    from pyorc import BackfillQuery, Condition, gt, eq, COMBINE_OR

    query = BackfillQuery(
        same_element=(gt("temp", 10), eq("qc", "pass")),
        top_level=(Condition("status", "eq", "verified"),),
        combine=COMBINE_OR,
    )
    report = BackfillService().query(sources, query)

API
===

.. automodule:: pyorc.backfill
   :members:
   :undoc-members:
