Migration planning
==================

The :mod:`compoundfiles.migration` module projects the directory entries of
one or more read-only compound files into a new repository.  It never rewrites
a source volume, and it never reads stream payloads to decide on names or
parents.  Stream identity is the pair ``(volume, directory entry number)``; a
destination path is never used as an identity, so two streams with identical
bytes remain two streams.

Two naming systems
------------------

Source paths use the reader's frozen rules: ``/``-separated components,
``bytes`` decoded as latin-1, and ASCII-only case-insensitive matching at each
storage.  A receipt can therefore always be resolved against the original
file.  Destination components are normalised with Unicode NFC and Unicode
casefold instead; every stream must have a unique normalised path and a stream
may not occupy a directory path.

Approvals and receipts
----------------------

:class:`Ticket` objects are approvals for one original directory entry.  They
may change the entry's name, its parent storage, or both, and carry a fee.
Changing a storage carries its entire subtree for one fee; moving or renaming
several streams pays each stream's fee.  A :class:`Receipt` pins an entry's
complete normalised destination path and is a constraint, not an action: it
costs nothing and never appears in the executed-approval list.  Unsigned
storages may merge into one destination directory; a signed storage keeps its
own destination exactly.

Planning
--------

:class:`MigrationPlanner` searches for the plan with the smallest total fee.
Among equal fees, the sorted list of executed approval numbers is compared
lexicographically and the earliest whole plan wins.  If no plan exists,
:attr:`Plan.conflicts` records a jointly sufficient set of original entries
and constraints: a normalised path for a collision, or the original
parent-child chain for a cycle.

The result is a :class:`Plan`.  Its ``manifest`` lists each stream's volume,
original directory entry number, original path, target name, target parent and
target path.  :meth:`Plan.extract` reads bytes by volume and entry number, and
:meth:`Plan.verify` re-reads every manifest stream to check it against the
original file.

Registry format
------------

.. code-block:: json

    {
      "volumes": [{"id": "vol", "path": "two-cafes.dat"}],
      "tickets": [
        {"approval": 10, "target": {"volume": "vol", "entry": 4},
         "new_name": "Annex", "fee": 3},
        {"approval": 11, "target": {"volume": "vol", "entry": 5},
         "new_name": "report-s", "fee": 2}
      ],
      "receipts": [
        {"number": 1, "target": {"volume": "vol", "entry": 6}}
      ]
    }

Run it with::

    python -m compoundfiles.migration registry.json --format json --verify

The command exits 0 for a satisfiable plan and 1 for an unsatisfiable one.
