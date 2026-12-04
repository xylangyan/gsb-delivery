Offline Audit
=============

:mod:`logbook.audit` reconciles archived receipts without reading an
external log store.  A work order supplies the constant handler,
processor, and logger configuration, the attachment and removal events,
task context copies, and the log calls.  The replayer applies events and
records in their given total order and reports which archive outlets
received each original number.

Replay rules
------------

- A logger's own handlers run before handlers on the application and
  task stacks.
- Application and task context handlers are merged by push order; the
  most recently pushed handler runs first.
- Handlers below the record's level are skipped.  A ``NullHandler`` with
  no filter stops the record before processing starts; one with a filter
  stops only when its filter accepts.
- Processors run once, immediately before the first handler that can
  handle the record.  Once processing starts it is not undone, even if a
  later filter rejects the record.
- Sinks report the processed tag.  A new record starts from its raw
  ``extra`` for every original; processing state is never carried over.
- A non-bubbling sink ends dispatch after it receives the record.

Work-order shape
----------------

.. code-block:: python

   {
       "handlers": {
           "T": {"level": "WARNING", "filter_tag": "review", "bubble": True},
           "S": {"level": "INFO"},
           "G": {"kind": "null", "level": "INFO"},
       },
       "processors": {"P": {"key": "tag", "value": "review"}},
       "logger_handlers": ["T"],
       "events": [
           {"seq": 1, "action": "push", "scope": "context", "processor": "P"},
           {"seq": 2, "action": "push", "scope": "context", "handler": "S"},
           {"seq": 3, "action": "copy", "task": "child", "parent": None},
           {"seq": 4, "action": "push", "scope": "application", "handler": "G"},
       ],
       "records": [
           {"number": "r1", "seq": 5, "level": "INFO", "task": "child"},
       ],
   }

Events use ``scope`` ``"logger"``, ``"application"``, or ``"context"``.
A context event's ``task`` names the task whose stack it changes; omitting
it changes the root context.  A ``copy`` event copies the parent's handler
and processor stacks at that point in the timeline.  Subsequent removals
in the parent do not affect the copy.

Intervals compact repeated events for consecutive original numbers:

.. code-block:: python

   {
       "intervals": [
           {"prefix": "r", "start": 10, "end": 42, "seq": 100, "level": "INFO"},
       ],
       "handlers": {...},
       "events": [...],
   }

All records in an interval share its task, level, and ``extra``.  The
replayer caches dispatch outcomes by stack snapshot and record contents,
so a long interval of stateless originals does not rerun the same chain
for every number.

Reporting
---------

:func:`audit_shift` returns an :class:`AuditReport`.  ``report.result``
looks up one original number, and ``report.summary()`` tallies archive
outlets, tags seen at each outlet, stopping handlers, and originals that
never started processing.  ``report.as_dict()`` is JSON-ready for a
receipt reconciliation file.

.. code-block:: python

   from logbook.audit import audit_shift

   report = audit_shift(work_order)
   print(report.result("r1").deliveries)
   print(report.summary()["never_processed"])

The command-line form reads a JSON work order:

.. code-block:: console

   $ python -m logbook.audit work-order.json

API
---

.. automodule:: logbook.audit
   :members:
