================
 mutagen-roster
================

------------------------------------------------------
preflight and execute roster alias dictionary migrations
------------------------------------------------------

:Manual section: 1


SYNOPSIS
========

**mutagen-roster** --manifest *manifest.json* --node *node.json*
[--node *node.json* ...] [--pending *pending.json*]
*command* [*arguments*]


DESCRIPTION
===========

**mutagen-roster** moves an ID3v2.3 MP3 collection from one alias
dictionary edition to another while queries stay available on every node.

The publisher keeps no private state.  Each step is either an atomic
replacement of one file's ``TXXX:ROSTER`` value or an update of one node's
dictionary.  Re-running the command after an interruption resumes from the
files, nodes, manifest and pending list as they are on disk.

COMMANDS
========

``preflight``
    Check the whole batch without changing anything.  Reports ``ready``,
    ``waiting`` for named pending requests, or ``conflict`` with the
    missing padding or conflicting temporary alias meaning.

``plan``
    Print the remaining atomic steps as JSON.

``status``
    Print the current files, nodes, pending requests and next actions.

``step``
    Execute exactly one atomic step.

``run``
    Execute steps until the next step is blocked or the migration is
    complete.  ``--max-steps`` limits the number of executed steps.

``resolve`` *query*
    Resolve an alias such as ``@a``, ``@dock`` or a direct JSON roster
    list such as ``'["Li","An"]'`` against the nodes.

TEMP ALIAS
==========

``@dock`` is the only temporary alias permitted by this tool.  It is
registered directly on each node, survives a whole-dictionary replacement
and is withdrawn only after every pending request that took it has
completed.

SEE ALSO
========

:manpage:`mid3v2(1)`, :manpage:`mutagen-inspect(1)`
