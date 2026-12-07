.. currentmodule:: datatest

.. meta::
    :description: Joint submission roster preflight reference
    :keywords: datatest, roster, preflight, validate.order


################################
Joint Submission Roster Preflight
################################

.. autofunction:: preflight

.. autoclass:: Manifest

    .. automethod:: from_data
    .. automethod:: add_binding
    .. automethod:: lock
    .. automethod:: unlock
    .. automethod:: set_fee
    .. automethod:: solve
    .. automethod:: original_validation
    .. automethod:: segment_receipt

.. autoclass:: PreflightResult

.. autoclass:: Roster

.. autofunction:: verify_receipts

.. autofunction:: build_large_example

*****************
Manifest Format
*****************

A manifest is a mapping with the following keys.  Only ``segments`` is
required; the other keys default to empty values::

    {
      "entries": {"A1": {"gate": "查架", "ledger": "称量"}, ...},
      "segments": [
        {
          "name": "S1",
          "gate": {"order": ["A1", "A2", "B"],
                   "target": ["查架", "收件"]},
          "ledger": {"order": ["A2", "A1", "B"],
                     "target": ["称量", "封存"]}
        }
      ],
      "fees": {"A2": 1, "A1": 9},
      "holdable": ["A2", "A1"],
      "bindings": [["A2", "C2"]],
      "locks": ["C1"],
      "priority": ["A2", "A1", "C2", "C1", "B"]
    }

- ``entries`` supplies each delivery number's display value per exit.
  Values can differ between exits, and a number can appear at only one.
- ``segments`` lists independently checked batch segments.  Each
  segment may use arbitrary exit names through ``exits``; ``gate`` and
  ``ledger`` are the common defaults.
- ``fees`` is the cost to withhold each delivery number.
- ``holdable`` limits candidate numbers; omitted means any number with
  a fee can be withheld.
- ``bindings`` are packing-list groups.  A group is withheld as a unit
  or retained as a unit.  A locked member disables the whole group.
- ``locks`` are delivery numbers that may not be withheld.
- ``priority`` decides ties between rosters of equal cost: earlier ids
  are withheld first.

An ordered item can be a plain id, a ``(id, value)`` pair, or a mapping
with ``id``, ``value``, and optional ``position``.  To express positions
in one global original sequence, use explicit ``position`` values or an
exit-level ``start`` offset.

*******************
Receipt Semantics
*******************

Each receipt segment reports, at every exit:

- ``original``: every entry in the exit's original order with its real
  ``position``;
- ``original_validation``: the literal ``validate.order`` result on the
  unmodified order;
- ``withheld`` and ``retained``: the post-hold split;
- ``validation``: the literal ``validate.order`` result on retained
  values.

``preflight`` never adjusts old differences.  When a locked component
cannot be satisfied, the result is invalid, ``conflicts`` lists only
the connected components that failed, and their validation records
repeat the real ``validate.order`` differences.  Independent segments
elsewhere still solve and remain valid.

``recomputed_segments`` and ``reused_segments`` report incremental
work: a new cross-segment binding recomputes only the newly connected
component, while unrelated components are reused from cache.
