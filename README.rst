pygtrie
=======

.. image:: https://readthedocs.org/projects/pygtrie/badge/?version=latest
   :target: http://pygtrie.readthedocs.io/en/latest/
   :alt: Documentation Status (latest)

.. image:: https://readthedocs.org/projects/pygtrie/badge/?version=stable
   :target: http://pygtrie.readthedocs.io/en/stable/
   :alt: Documentation Status (stable)

pygtrie is a Python library implementing a trie data structure.

`Trie data structure <http://en.wikipedia.org/wiki/Trie>`_, also known
as radix or prefix tree, is a tree associating keys to values where
all the descendants of a node have a common prefix (associated with
that node).

The trie module contains ``Trie``, ``CharTrie`` and ``StringTrie``
classes each implementing a mutable mapping interface, i.e. ``dict``
interface.  As such, in most circumstances, ``Trie`` could be used as
a drop-in replacement for a ``dict``, but the prefix nature of the
data structure is trie’s real strength.

The module also contains ``PrefixSet`` class which uses a trie to
store a set of prefixes such that a key is contained in the set if it
or its prefix is stored in the set.

Features
--------

- A full mutable mapping implementation.

- Supports iterating over as well as deleting a subtrie.

- Supports prefix checking as well as shortest and longest prefix
  look-up.

- Extensible for any kind of user-defined keys.

- A PrefixSet supports “all keys starting with given prefix” logic.

- Can store any value including None.

Installation
------------

To install pygtrie, run::

    pip install pygtrie

Or download the sources and save ``pygtrie.py`` file with your
project.

Upgrading from 0.9.x
--------------------

The 1.0 release introduced backwards incompatibility in naming.  The
module has been renamed from ``trie`` to ``pygtrie``.  Fortunately,
updating scripts using pygtrie should boil down to replacing::

    from pytrie import trie

with::

    import pygtrie as trie

Versioned routing tables
------------------------

``routing`` (a companion module in this repository) adds signed routing-table
versions on top of ``StringTrie``::

    import routing

    archive = routing.RoutingArchive()
    archive.add_version('v1', {'NW': 'A', 'NW/2': 'B',
                               'NW/2/x': 'X1', 'NW/20': 'Z'})
    archive.set_registrations([(10, 'NW/2/x/q'), (11, 'NW/2/y'),
                               (12, 'NW/20/y'), (13, 'NW/2/x/q')])
    archive.new_version('v2', 'v1', [('set_prefix', 'NW/2', 'C'),
                                     ('set', 'NW/2/x', 'X2')])

    archive.changes('v1', 'v2')
    # {('X1', 'X2'): ChangeGroup(count=2, min_item_id=10),
    #  ('B', 'C'): ChangeGroup(count=1, min_item_id=11)}

    archive.item_rules(10, 'v1', 'v2')
    # ItemRules(path='NW/2/x/q',
    #           old=Rule(path='NW/2/x', receipt='X1'),
    #           new=Rule(path='NW/2/x', receipt='X2'))

Versions are mutated with ordinary trie operations, so point assignment and
point deletion affect only the key itself while ``table[path:] = value`` and
``del table[path:]`` replace or remove the whole subtrie.  A slip resolves to
the rule at its longest valued prefix, and is pending when no such prefix
exists.  Change summaries are grouped by the old and new receipt number
together with the smallest item number, never by a display name.

Change summaries are computed from the structural difference between the two
rule tables against a registration index built once.  Changed regions are
summed in one step and nested changed rules are subtracted, so an unchanged
directory slice is never walked item by item, and a comparison does not run
two longest-prefix lookups per slip even for millions of registrations.
