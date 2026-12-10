Splitting a keyword into two formats
===================================

Some archives only accept formatted (ascii) RES files while a terminal only
accepts unformatted (binary) RES files.  :func:`resfo.plan_split` plans one
shared piece table for both, so the ``n``-th occurrence of a keyword is the
same record on both ends, and then :func:`resfo.write_split` writes the two
files from that same plan.

A work order gives the ordered plates (the values of the keyword), the
adjacent positions where the sequence may be cut, and each end's capacity in
bytes::

    import resfo

    order = resfo.WorkOrder(
        "WELLS   ",
        ["A-01", "A-02", "A-03", "A-04", "A-05"],
        cuts=[0, 2, 5],
    )

    plan = resfo.write_split(
        order,
        "wells.fegrid",
        "wells.egrid",
        formatted_limit=200,
        unformatted_limit=150,
        manifest="wells.json",
    )

Both files use the physical pieces ``0:2`` and ``2:5``.  The manifest is a
separate provenance record and is not counted against either limit.

Capacities are the actual bytes written, including the record headers and the
formatting overhead of each end.  The planner minimises the total of the two
files and raises :class:`resfo.SplitPlanError` when no shared piece table
fits.  The error names the blocked side (``formatted`` or ``unformatted``),
or ``joint`` when each side fits alone but they cannot share one piece table,
and lists the original plates that are stuck.

Every plate can be looked up by its original position, which keeps repeated
well names apart::

    >>> import os
    >>> import tempfile
    >>> import resfo
    >>> order = resfo.WorkOrder(
    ...     "WELLS   ",
    ...     ["A-01", "A-02", "A-03", "A-04", "A-05"],
    ...     cuts=[0, 2, 5],
    ... )
    >>> directory = tempfile.mkdtemp()
    >>> plan = resfo.write_split(
    ...     order,
    ...     os.path.join(directory, "wells.fegrid"),
    ...     os.path.join(directory, "wells.egrid"),
    ...     formatted_limit=200,
    ...     unformatted_limit=150,
    ... )
    >>> location = plan.location("WELLS   ", 3)
    >>> location.plate
    'A-04'
    >>> location.formatted.byte_offset >= 0
    True
    >>> location.unformatted.byte_offset >= 0
    True

Plate text is stored without the trailing filler spaces that older files use
for padding.  A plate may be up to 99 characters, and the native record width
may be any width that still holds all plates in a piece.
