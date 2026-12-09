scheduling module
=================

The :mod:`pyluach.scheduling` subpackage builds one joint task book for two
pavilions that register memorial days on both the Gregorian and Hebrew
calendars.

Rules enforced by :class:`~pyluach.scheduling.JointScheduler`:

* the original memorial day, the sunset day-boundary source and the local
  counter day actually booked are all traceable;
* one unified visitor is served at most once per memorial year, so duplicate
  cross-pavilion tickets are grouped with their linkage evidence;
* reservations only fit inside approved operating windows and their
  capacities, including a single pooled quota when both pavilions draw on the
  same window;
* a closure ticket only affects the reservations it links; without a valid
  replacement permit those reservations stay pending and no alternative date
  is chosen automatically;
* the book maximises the number of approved and actually serviceable
  reservations, breaking ties by ticket priority and then the smaller
  appointment number;
* historical books are kept by version and can be reopened.

.. automodule:: pyluach.scheduling
   :members:
   :imported-members:
