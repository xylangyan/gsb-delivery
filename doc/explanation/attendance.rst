Attendance reconciliation
=========================

A shared work calendar usually mixes several kinds of blocks, and not every block
marked as busy counts as working time:

* **confirmed** events (``STATUS:CONFIRMED``) prove actual on-site presence,
* **tentative** events (``STATUS:TENTATIVE``, or events without a status) are only
  pre-booked slots: they are listed for review but never add working time,
* **leaves** do not count by themselves either; an approved leave may retract the
  coverage provided by the specific confirmed events it refers to.

A leave points at the events it is allowed to cancel through the standard iCalendar
``RELATED-TO`` property, using the custom relation type ``LEAVE``:

::

   >>> from datetime import datetime
   >>> from urllib.parse import urlparse
   >>> from ics import Attendee, Calendar, Event, add_leave_relation

   >>> def shift(uid, begin, end, status="CONFIRMED"):
   ...     return Event(
   ...         uid=uid, summary=uid, begin=begin, end=end, status=status,
   ...         attendees=[Attendee(urlparse("mailto:alice@example.com"))],
   ...     )

   >>> day = datetime(2026, 12, 1)
   >>> def at(hour, minute=0):
   ...     return day.replace(hour=hour, minute=minute)

Two confirmed records overlap: ``09:00-10:00`` and ``09:30-10:30``. An approved
leave covers ``09:45-10:00``.

Coverage is computed per confirmed event, and only the leaves explicitly referring
to an event may cut holes into it. When the leave is only allowed to retract the
first record, the second record still proves presence during ``09:45-10:00``, so the
total presence stays 90 minutes:

::

   >>> first = shift("first", at(9), at(10))
   >>> second = shift("second", at(9, 30), at(10, 30))
   >>> leave = shift("leave", at(9, 45), at(10), status=None)
   >>> add_leave_relation(leave, "first")
   >>> hold = shift("hold", at(10, 30), at(11), status="TENTATIVE")
   >>> calendar = Calendar(events=[first, second, leave, hold])

   >>> report = calendar.timeline.attendance(at(8), at(12))
   >>> worksheet = report.for_person("alice@example.com")
   >>> worksheet.total_minutes
   90.0
   >>> [(s.begin.strftime("%H:%M"), s.end.strftime("%H:%M"))
   ...  for s in worksheet.timeline()]
   [('09:00', '10:30')]

The tentative block is reported separately for review and contributes nothing:

::

   >>> [slot.event.uid for slot in worksheet.tentative]
   ['hold']
   >>> worksheet.total_minutes
   90.0

If the same leave is allowed to retract **both** records, the ``09:45-10:00`` slice
loses all coverage and the total drops to 75 minutes, with the output split at the
real overlap boundaries:

::

   >>> add_leave_relation(leave, "second")
   >>> worksheet = calendar.timeline.attendance(at(8), at(12)).for_person(
   ...     "alice@example.com"
   ... )
   >>> worksheet.total_minutes
   75.0
   >>> [(s.begin.strftime("%H:%M"), s.end.strftime("%H:%M"))
   ...  for s in worksheet.timeline()]
   [('09:00', '09:45'), ('10:00', '10:30')]

Every deduction keeps the concrete time range and both events involved, so the
worksheet stays auditable back to the original calendar:

::

   >>> [(d.leave.uid, d.target_uid, int(d.duration.total_seconds() // 60))
   ...  for d in worksheet.deductions]
   [('leave', 'first', 15), ('leave', 'second', 15)]

Relations lacking evidence
--------------------------

A leave may only cancel coverage that actually exists. If it refers to an event uid
absent from the calendar (or one it never intersects), nothing is retracted and the
relation is reported instead:

::

   >>> orphan = shift("orphan-leave", at(11), at(11, 30), status=None)
   >>> add_leave_relation(orphan, "does-not-exist")
   >>> calendar.events.append(orphan)
   >>> worksheet = calendar.timeline.attendance(at(8), at(12)).for_person(
   ...     "alice@example.com"
   ... )
   >>> [(m.leave.uid, m.target_uid) for m in worksheet.missing_relations]
   [('orphan-leave', 'does-not-exist')]

The same information is available across all persons through
``AttendanceReport.missing_relations``. Pass ``person=`` (with or without the
``mailto:`` prefix) to limit the query to one attendee; otherwise one
:class:`ics.PersonAttendance` worksheet is produced per attendee.
