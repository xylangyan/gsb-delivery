Roster migrations
=================

``mutagen.roster`` moves a batch of ID3v2.3 MP3 files from one alias
dictionary edition to another while query nodes stay online.  The same
operations are available from the :manpage:`mutagen-roster(1)` command.

The model
---------

A file stores its roster under the ``TXXX:ROSTER`` frame.  The value is
either an alias such as ``@a`` or a JSON string array such as
``["Li","An"]``.  Aliases are resolved by query nodes, each of which has a
formal dictionary and a set of temporary registrations.

The publisher has no private state.  It re-reads the manifest, the nodes,
the audio files and the pending list before every step and derives the next
action from them.  Interrupting it is therefore always safe: construct a new
:class:`mutagen.roster.RosterMigration` and continue.

Each step is exactly one of:

* atomically replacing one file's ``TXXX:ROSTER`` value, or
* replacing a node's whole formal dictionary or temporary registration.

The order is fixed:

1. Stage every file into a value which resolves to its names on both
   editions.  The direct JSON roster is preferred; ``@dock`` is the only
   permitted temporary alias and is used only when the remaining padding
   cannot hold the direct roster.
2. Swap node dictionaries.  A swap is blocked while a pending request has
   already taken an alias whose meaning would change.
3. Advance each file to its target alias.
4. Withdraw ``@dock`` from every node once no pending request still
   needs it, and report completion.

Bytes that are not the roster
-----------------------------

:func:`mutagen.roster.rewrite_roster_value` replaces only the
``TXXX:ROSTER`` frame and adjusts trailing zero padding.  The tag size, the
bytes after the tag and the first audio frame offset are unchanged.  Other
frames, including compressed and unknown frames, keep their original bytes
and relative order.  The ROSTER frame is uncompressed Latin-1, its
description and its single text value are each terminated by one zero byte.

The legacy view
---------------

:func:`mutagen.roster.read_tpe1_groups` implements the old registration
tool: it takes the first value of the ID3v2.3 ``TPE1`` frame and splits it
on the half-width ``/``.  The migration never rewrites ``TPE1``, so the old
grouping is identical before and after.

Preflight
---------

Always call :meth:`mutagen.roster.RosterMigration.preflight` first.  It
returns a :class:`mutagen.roster.Feasibility`:

``ready``
    The batch can be migrated.

``waiting``
    One or more pending requests must complete first.  ``waiting_requests``
    names them.  Nothing has been changed.

``conflict``
    No representation fits the available padding, or two items would need
    ``@dock`` with different meanings.  ``missing`` explains what each
    named item lacks.  Nothing has been changed.

The distinction matters: a waiting request is resumable once it completes,
while a padding conflict requires changing the data or the batch.
