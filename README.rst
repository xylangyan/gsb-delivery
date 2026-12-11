::

    TinyDB __  _                                   __
          / /_(_)__  __ _________ _______  _______/ /
         / __/ / _ \/ // / __/ -_) __/ _ \/ __/ _  /
         \__/_/_//_/\_, /_/  \__/\__/\___/_/  \_,_/
                   /___/


**Supported Pythons:** 3.6+

Tinyrecord is a library which implements atomic
transaction support for the `TinyDB`_ NoSQL database.
It uses a record-first then execute architecture which
allows us to minimize the time that we are within a
thread lock. Usage example:

.. code-block:: python

    from tinydb import TinyDB, where
    from tinyrecord import transaction

    table = TinyDB('db.json').table('table')
    with transaction(table) as tr:
        # insert a new record
        tr.insert({'username': 'john'})
        # update records matching a query
        tr.update({'invalid': True}, where('username') == 'john')
        # delete records
        tr.remove(where('invalid') == True)
        # update using a function
        tr.update(updater, where(...))
        # insert many items
        tr.insert_multiple(documents)

Note that due to performance reasons you cannot view
the data within a transaction unless you've committed.
You will have to call operations on the transaction
object and not the database itself. Since tinyrecord
works with dictionaries and the latest API, it will
only support the latest version (**4.x**).

Installation is as simple as ``pip install tinyrecord``.

.. image:: https://github.com/eugene-eeo/tinyrecord/actions/workflows/test.yml/badge.svg
    :target: https://github.com/eugene-eeo/tinyrecord/actions/workflows/test.yml
.. _TinyDB: https://github.com/msiemens/tinydb

Settlement replay
-----------------

``tinyrecord`` can also select and replay the cheapest valid
deliverable from an ordered settlement stream. Each ticket records a
verbatim operation, its actual cost, and whether its release permission
is still valid::

    from tinyrecord import (PaperEvidence, Ticket, settle,
                            transaction)
    from tinyrecord.operations import InsertMultiple, Remove, Update

    tickets = [
        Ticket('①', InsertMultiple([{'name': 'A', 'qty': 1}]), cost=1),
        Ticket('②', InsertMultiple([{'name': 'B', 'qty': 1}]), cost=1),
        Ticket('③', Remove(doc_ids=[2]), cost=1),
        Ticket('④', InsertMultiple([{'name': 'C', 'qty': 1}]), cost=1),
        Ticket('⑤', Remove(doc_ids=[3]), cost=1),
        Ticket('⑥', Remove(doc_ids=[4]), cost=1),
        Ticket('⑦', InsertMultiple([{'name': 'D', 'qty': 1}]), cost=1),
        Ticket('⑧', Update({'qty': 7}, doc_ids=[2]), cost=1),
    ]
    tickets[3].paper = PaperEvidence(4, {'name': 'C'})

    result = settle(table, tickets)
    if result.ok:
        print(result.cost, result.numbers, result.table_state)
    else:
        print(result.as_dict())

A deliverable is an order-preserving subset of the stream that
reproduces the final table of the complete stream, retains every
required ticket, omits revoked tickets, and still satisfies each paper
ticket where that paper was originally issued. Among feasible subsets
the lowest total cost wins; ties go to the earliest original-number
sequence.

Planning is read-only. The initial ledger is read once, candidate
subsets are compared in memory, and only the winning operations are
committed in a single transaction. If no feasible subset exists,
``settle`` returns a ``Receipt`` naming the conflicting inputs instead
of writing a partial result.
